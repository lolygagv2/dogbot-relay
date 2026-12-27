"""Frame Feed v1 (contract 1.0, 2026-12-26): relay acceptance A1-A3, B2-B5, C1-C5, D1-D4.
B1 (a real batch) needs the Claude API and is run by hand."""
import asyncio
import base64
import io
import json
import random
import uuid
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi import HTTPException

import app.database as db
from frame_feed import api, contract as c, export, import_folder, label_job, review, store
from tests.conftest import ELSA
from tests.test_dog_identity import FakeWS, app_actor, conn_actor, jpeg

DEV = "robot_t"
AUTH = ("morgan", "test-password")


def run(co):
    return asyncio.run(co)


@pytest.fixture()
def ff(robot, monkeypatch, tmp_path):
    from app.config import get_settings
    s = get_settings()
    for k, v in {"frame_feed_enabled": True, "dog_identity_enabled": False, "media_storage_dir": str(tmp_path / "media"),
                 "frame_label_model": "claude-sonnet-5-6", "frame_label_anthropic_api_key": "", "anthropic_api_key": "k",
                 "frame_review_user": AUTH[0], "frame_review_password": AUTH[1],
                 "frame_review_owner_ids": "user_t1"}.items():
        monkeypatch.setattr(s, k, v)
    store.init_tables()
    return s


def msg(**kw) -> dict:
    return {"type": "photo_upload", "kind": "frame_sample", "sample_id": str(uuid.uuid4()),
            "captured_at": "2026-12-26T10:00:00.123Z", "reason": "periodic", "burst_id": None, "burst_seq": None,
            "tag_text": None, "mode": "idle", "cue": None,
            "box": {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4, "conf": 0.8}, "frame_w": 1920, "frame_h": 1080,
            "light_level": 60, "ir_mode": False, "pan_deg": 5, "tilt_deg": -3, "camera_id": "imx708_wide",
            "local_label": None, "local_conf": None, "dog_id": ELSA, "detector_model": "d", "pose_model": "p",
            "image": base64.b64encode(jpeg(320, 240)).decode(), **kw}


def upload(m: dict) -> dict:
    ws = FakeWS()
    run(api.handle_photo_upload(DEV, "user_t1", m, ws))
    return ws.sent[-1]


def rows(sql: str, *args) -> list[dict]:
    with db.db_connection() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def add(n=1, **kw) -> list[str]:
    ids = []
    for _ in range(n):
        m = msg(**kw)
        assert upload(m)["ok"]
        ids.append(m["sample_id"])
    return ids


def claude_label(sample_id, posture="sit", model="claude-sonnet-5-6", owner_word="calm"):
    with db.db_connection() as conn:
        store.insert_frame_label(conn, sample_id, "claude", posture=posture, confidence=0.9, model=model,
                                 owner_word=owner_word)
        conn.execute("UPDATE frame_sample SET label_state = 'labeled' WHERE sample_id = ?", (sample_id,))
        conn.commit()


# ---------------------------------------------------------------- L1


def test_a1_three_uploads_one_repeated(ff):
    ms = [msg(), msg(local_label="lying", local_conf=0.7), msg(local_label="rollover", local_conf=0.6)]
    acks = [upload(m) for m in [*ms, ms[0]]]
    assert all(a["ok"] and a["type"] == "photo_upload_ack" and a["kind"] == "frame_sample" for a in acks)
    assert [a["duplicate"] for a in acks] == [False, False, False, True]
    assert acks[3]["photo_id"] == acks[0]["photo_id"] and acks[3]["sample_id"] == ms[0]["sample_id"]
    got = rows("SELECT * FROM frame_sample")
    assert len(got) == 3 and len(list(store.image_path("x").parent.glob("*.jpg"))) == 3
    r = next(r for r in got if r["sample_id"] == ms[0]["sample_id"])
    assert (r["label_state"], r["label_attempts"], r["in_ruler"], r["owner_user_id"]) == ("pending", 0, 0, "user_t1")
    assert json.loads(r["box"]) == ms[0]["box"] and r["ir_mode"] == 0 and r["light_level"] == 60
    photos = rows("SELECT * FROM photo WHERE kind = 'frame_sample'")
    assert len(photos) == 3 and all(p["expires_at"] is None for p in photos)
    robot_rows = {x["sample_id"]: x for x in rows("SELECT * FROM frame_label")}
    assert len(robot_rows) == 2   # none for local_label null
    assert robot_rows[ms[1]["sample_id"]]["posture"] == "down" and robot_rows[ms[2]["sample_id"]]["posture"] == "other"


def test_a1_uploaded_file_moves_out_of_media(ff):
    from app.services import media_files
    name = f"{DEV}_abcd1234.jpg"
    (media_files.media_dir() / name).write_bytes(jpeg(320, 240))
    m = msg(image_url=f"/api/media/download/{name}")
    del m["image"]
    assert upload(m)["ok"] and store.image_path(m["sample_id"]).is_file()
    assert not (media_files.media_dir() / name).exists()
    (media_files.media_dir() / "robot_x_abcd1234.jpg").write_bytes(jpeg())
    m = msg(image_url="/api/media/download/robot_x_abcd1234.jpg")
    del m["image"]
    assert upload(m)["error"] == "image_not_found"
    assert (media_files.media_dir() / "robot_x_abcd1234.jpg").exists()


def test_a2_flag_off_acknowledged_and_discarded(ff):
    ff.frame_feed_enabled = False
    assert upload(msg())["ok"] is True
    assert not rows("SELECT * FROM frame_sample") and not rows("SELECT * FROM photo")
    assert not list(store.image_path("x").parent.glob("*.jpg"))


def test_a3_expiry_and_media_cleanup_keep_samples(ff):
    import os
    from app.services import dog_identity, media_files
    ids = add(3)
    for i in ids:
        os.utime(store.image_path(i), (1, 1))
    dog_identity.expire_photos()
    media_files.cleanup_old_files()
    assert len(rows("SELECT * FROM frame_sample")) == 3 and len(rows("SELECT * FROM photo")) == 3
    assert all(store.image_path(i).is_file() for i in ids)


@pytest.mark.parametrize("change,error", [({"sample_id": "x"}, "bad_sample_id"), ({"reason": "import"}, "bad_reason"),
                                          ({"captured_at": "yesterday"}, "bad_captured_at"), ({"image": "eA=="}, "bad_image"),
                                          ({"burst_id": "x"}, "bad_burst")])
def test_bad_uploads_store_nothing(ff, change, error):
    ack = upload(msg(**change))
    assert ack["ok"] is False and ack["error"] == error and not rows("SELECT * FROM frame_sample")


def test_cap_deletes_oldest_unprotected(ff):
    ids = add(5)
    with db.db_connection() as conn:
        conn.execute("UPDATE frame_sample SET in_ruler = 1 WHERE sample_id = ?", (ids[0],))
        store.insert_frame_label(conn, ids[1], "owner", posture="sit", confidence=1.0)
        conn.commit()
    assert store.enforce_cap() == 0
    assert store.enforce_cap(max_bytes=0) == 3
    assert {r["sample_id"] for r in rows("SELECT sample_id FROM frame_sample")} == set(ids[:2])
    assert [store.image_path(i).exists() for i in ids] == [True, True, False, False, False]


# ---------------------------------------------------------------- L2


class FakeBatches:
    """messages.batches of the anthropic client; answer(custom_id, params) gives each result."""

    def __init__(self, answer):
        self.answer, self.made = answer, []

    def create(self, requests):
        self.made.append(requests)
        return NS(id=f"batch_{len(self.made)}")

    def retrieve(self, batch_id):
        return NS(processing_status="ended")

    def results(self, batch_id):
        for r in reversed(self.made[int(batch_id.split("_")[1]) - 1]):   # any order
            a = self.answer(r["custom_id"], r["params"])
            if isinstance(a, str):
                yield NS(custom_id=r["custom_id"], result=NS(type=a))
                continue
            yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=NS(
                stop_reason="end_turn", content=[NS(type="thinking"), NS(type="text", text=json.dumps(a))],
                usage=NS(input_tokens=100, output_tokens=10))))


def client(answer):
    return NS(messages=NS(batches=FakeBatches(answer)))


SINGLE = {"dog_visible": True, "dog_count": 1, "posture": "sit", "signals": ["panting"], "owner_word": "calm",
          "confidence": 1.7, "note": "n" * 200}


def good(custom_id, params):
    if custom_id.startswith("s_"):
        return SINGLE
    seqs = [int(b["text"][6:-1]) for b in params["messages"][0]["content"] if b.get("text", "").startswith("Frame")]
    return {"dog_visible": True, "frames": [{"burst_seq": s, "posture": "moving"} for s in seqs], "action": "a" * 60,
            "signals": [], "owner_word": "playful", "confidence": 0.5, "note": ""}


def add_burst(n=15, settled=True, **kw) -> str:
    burst = str(uuid.uuid4())
    for i in range(n):
        add(burst_id=burst, burst_seq=i, reason=kw.get("reason", "cue"),
            **{k: v for k, v in kw.items() if k != "reason"})
    if settled:
        with db.db_connection() as conn:
            conn.execute("UPDATE frame_sample SET received_at = '2026-12-26T00:00:00.000Z' WHERE burst_id = ?", (burst,))
            conn.commit()
    return burst


def test_singles_and_bursts_are_labeled(ff):
    add(3)
    burst, fresh = add_burst(), add_burst(settled=False)
    cl = client(good)
    r = label_job.run(cl, "claude-sonnet-5-6", 100)
    assert (r.requests, r.ok, r.failed) == (4, 4, 0)
    single = rows("SELECT l.* FROM frame_label l JOIN frame_sample s USING (sample_id) WHERE burst_id IS NULL")
    assert len(single) == 3
    assert all((x["confidence"], len(x["note"]), x["model"], x["prompt_version"], x["label_set_version"]) ==
               (1.0, 120, "claude-sonnet-5-6", "ff-1", "ls-1") for x in single)
    bl = rows("SELECT * FROM burst_label")
    assert len(bl) == 1 and bl[0]["burst_id"] == burst and len(bl[0]["action"]) == 40
    states = {x["burst_seq"]: x["label_state"] for x in rows("SELECT * FROM frame_sample WHERE burst_id = ?", burst)}
    picked = [k for k, v in states.items() if v == "labeled"]
    assert len(picked) == 8 and picked[0] == 0 and picked[-1] == 14 and set(states.values()) == {"labeled", "skipped"}
    assert {x["label_state"] for x in rows("SELECT * FROM frame_sample WHERE burst_id = ?", fresh)} == {"pending"}
    run_row = rows("SELECT * FROM frame_label_run")[0]
    assert (run_row["n_requests"], run_row["n_ok"], run_row["input_tokens"], run_row["output_tokens"]) == (4, 4, 400, 40)
    assert run_row["finished_at"] and json.loads(run_row["batch_ids"]) == ["batch_1"]


@pytest.mark.parametrize("bad", [{**SINGLE, "posture": "sitting"}, {**SINGLE, "signals": ["wagging"]},
                                 {**SINGLE, "owner_word": "glad"}, "errored", "expired", "canceled"])
def test_b2_bad_result_stores_nothing(ff, bad):
    sid = add()[0]
    for attempt, state in ((1, "pending"), (2, "pending"), (3, "failed")):
        label_job.run(client(lambda i, p: bad), "claude-sonnet-5-6", 10)
        s = rows("SELECT * FROM frame_sample")[0]
        assert (s["label_attempts"], s["label_state"]) == (attempt, state)
    assert not rows("SELECT * FROM frame_label WHERE sample_id = ?", sid)
    assert label_job.run(client(good), "claude-sonnet-5-6", 10) is None


def test_b3_no_key_or_flag_off_changes_nothing(ff, monkeypatch, caplog):
    add()
    caplog.set_level("INFO", logger="frame_feed.label_job")
    monkeypatch.setattr(label_job, "run", lambda *a, **k: pytest.fail("must not run"))
    ff.anthropic_api_key = ""
    assert label_job.main([]) == 0 and len(caplog.records) == 1 and "no Claude API key" in caplog.text
    caplog.clear()
    ff.frame_feed_enabled = False
    assert label_job.main([]) == 0 and len(caplog.records) == 1 and "FRAME_FEED_ENABLED is 0" in caplog.text


def test_b4_request_text_carries_no_hints(ff):
    add(local_label="sit", local_conf=0.9, cue="sit", ir_mode=True)
    add_burst(30, reason="tag", tag_text="spin", ir_mode=None)
    reqs = {u["custom_id"][0]: label_job.build_request(u, "claude-sonnet-5-6") for u in label_job.pending_units(10)}
    texts = {k: [b["text"] for b in r["params"]["messages"][0]["content"] if b["type"] == "text"] for k, r in reqs.items()}
    assert texts["s"] == ["ir_mode: true"]
    assert texts["b"] == [f"Frame {n}:" for n in (0, 4, 8, 12, 17, 21, 25, 29)] + ["ir_mode: unknown"]
    assert {r["params"]["max_tokens"] for r in reqs.values()} == {label_job.MAX_TOKENS}
    for r in reqs.values():
        assert set(r["params"]) == {"model", "max_tokens", "system", "messages", "output_config"}
    print("\nsingle:", texts["s"], "\nburst:", texts["b"])


def test_b5_only_ruler_for_another_model(ff):
    ids = add(7)
    for i in ids:
        claude_label(i)
    with db.db_connection() as conn:
        conn.executemany("UPDATE frame_sample SET in_ruler = 1 WHERE sample_id = ?", [(i,) for i in ids[:5]])
        conn.commit()
    before = rows("SELECT sample_id, label_state, label_attempts FROM frame_sample")
    label_job.run(client(good), "claude-haiku-5-5", 100, only_ruler=True)
    assert len(rows("SELECT * FROM frame_label WHERE model = 'claude-haiku-5-5'")) == 5
    assert rows("SELECT sample_id, label_state, label_attempts FROM frame_sample") == before
    assert label_job.run(client(good), "claude-haiku-5-5", 100, only_ruler=True) is None
    label_job.run(client(lambda i, p: "errored"), "claude-opus-5-6", 100, only_ruler=True)
    assert rows("SELECT sample_id, label_state, label_attempts FROM frame_sample") == before


def test_batches_are_split(ff, monkeypatch):
    add(5)
    monkeypatch.setattr(label_job, "BATCH_MAX_REQUESTS", 2)
    cl = client(good)
    r = label_job.run(cl, "claude-sonnet-5-6", 4)
    assert [len(b) for b in cl.messages.batches.made] == [2, 2] and r.ok == 4


# ---------------------------------------------------------------- L3


def http(method, path, auth=AUTH, **kw):
    from app.main import app

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as h:
            return await h.request(method, "/frame-feed/review" + path, auth=auth, **kw)
    return run(go())


def test_c1_password_and_flag(ff):
    paths = ("", "/scores", "/counts", "/queue?queue=all", "/sample/x", "/image/x", "/burst/x")
    assert {http("GET", p, auth=None).status_code for p in paths} == {401}
    assert http("GET", "", auth=("morgan", "wrong")).status_code == 401 and http("GET", "").status_code == 200
    assert http("GET", "", headers={"Origin": "https://evil.example"}).status_code == 403
    for k in ("frame_review_user", "frame_review_password", "frame_review_owner_ids"):
        old = getattr(ff, k)
        setattr(ff, k, "")
        assert http("GET", "").status_code == 404
        setattr(ff, k, old)
    ff.frame_feed_enabled = False
    assert {http(m, p, auth=a).status_code for a in (AUTH, None) for m, p in
            [*(("GET", p) for p in paths), ("POST", "/ruler")]} == {404}


@pytest.mark.parametrize("have,want", [(500, 400), (50, 50)])
def test_c2_build_ruler(ff, have, want):
    combos = [("imx708_wide", 0), ("imx708_wide", 1), ("obsbot_tiny_se", 0)]
    with db.db_connection() as conn:   # rows only: no pictures needed here
        for i in range(have):
            cam, ir = combos[0 if i % 10 else 1 + i // 10 % 2]
            conn.execute("INSERT INTO frame_sample (sample_id, owner_user_id, photo_id, captured_at, reason, camera_id, "
                         "ir_mode, received_at) VALUES (?, 'user_t1', ?, 'x', 'periodic', ?, ?, 'x')", (f"s{i}", f"p{i}", cam, ir))
            store.insert_frame_label(conn, f"s{i}", "claude", posture="sit", confidence=1, model="claude-sonnet-5-6")
        conn.commit()
    assert http("POST", "/ruler", json={"action": "build"}).json()["added"] == want
    assert rows("SELECT COUNT(*) n FROM frame_sample WHERE in_ruler = 1")[0]["n"] == want
    assert http("POST", "/ruler", json={"action": "build"}).status_code == 409
    per = {(r["camera_id"], r["ir_mode"]): r["n"] for r in
           rows("SELECT camera_id, ir_mode, COUNT(*) n FROM frame_sample WHERE in_ruler = 1 GROUP BY 1, 2")}
    rare = {k: sum(i % 10 == 0 and i // 10 % 2 == n for i in range(have)) for n, k in enumerate(combos[1:])}
    assert {k: per[k] for k in rare} == rare   # the rare groups are taken whole
    assert http("POST", "/ruler", json={"action": "add"}).json()["added"] == min(100, have - want)


def test_ruler_takes_one_frame_per_burst(ff):
    b = [{"sample_id": f"b{i}", "burst_id": "b", "burst_seq": i, "reason": "treat", "camera_id": "c", "ir_mode": 0,
          "in_ruler": 0} for i in (0, 2, 4, 6, 8)]
    tag = [{**b[0], "sample_id": "t", "burst_id": "t", "reason": "tag"}]
    assert review.pick_ruler(b + tag, 10, random.Random(1)) == ["b4"]
    b[2]["in_ruler"] = 1   # already chosen: no second frame of the same burst
    assert review.pick_ruler(b, 10, random.Random(1)) == []


def test_c3_save_owner_label(ff):
    sid = add(local_label="lie", local_conf=0.8)[0]
    claude_label(sid, "sit")
    d = http("GET", f"/sample/{sid}").json()
    assert d["start"]["posture"] == "sit" and "local_label" not in json.dumps(d)
    body = {**d["start"], "posture": "down", "seen_dog_id": ELSA}
    assert http("POST", f"/sample/{sid}", json=body).json()["local_label"] == "lie"
    http("POST", f"/sample/{sid}", json={**body, "posture": "stand"})
    own = rows("SELECT * FROM frame_label WHERE source = 'owner' ORDER BY rowid")
    assert [(o["posture"], o["confidence"], o["seen_dog_id"], o["model"]) for o in own] == \
        [("down", 1.0, ELSA, None), ("stand", 1.0, ELSA, None)]
    with db.db_connection() as conn:
        assert store.chosen_label(conn, sid)["posture"] == "stand"
    assert http("GET", f"/sample/{sid}").json()["local_label"] == "lie"
    for bad in ({"posture": "sitting"}, {"signals": ["x"]}, {"seen_dog_id": "someone-elses-dog"}):
        assert http("POST", f"/sample/{sid}", json={**body, **bad}).status_code == 422


def test_other_accounts_samples_are_invisible(ff):
    sid = add()[0]
    ff.frame_review_owner_ids = "user_t2"
    assert http("GET", "/queue?queue=all").json()["ids"] == []
    assert {http("GET", f"/{p}/{sid}").status_code for p in ("sample", "image")} == {404}
    assert http("POST", f"/sample/{sid}", json=SINGLE).status_code == 404


def test_c4_scores(ff):
    ids = add(10, local_label="sit", local_conf=0.5)
    add(1)   # not in the ruler
    with db.db_connection() as conn:
        for n, i in enumerate(ids):
            conn.execute("UPDATE frame_sample SET in_ruler = 1 WHERE sample_id = ?", (i,))
            store.insert_frame_label(conn, i, "claude", posture="down" if n < 3 else "cant_tell" if n == 3 else "sit",
                                     confidence=1, model="claude-sonnet-5-6", owner_word="calm")
            store.insert_frame_label(conn, i, "owner", posture="cant_tell" if n == 9 else "down" if n == 8 else "sit",
                                     confidence=1, owner_word="calm" if n < 5 else "happy")
        conn.commit()
    s = review.compute_scores(["user_t1"])
    robot, claude = s["All"][""]
    assert (robot["source"], robot["n"], claude["source"], claude["n"]) == ("robot", 10, "claude-sonnet-5-6", 10)
    assert robot["posture_agreement"] == 8 / 9 and robot["down_called_sit"] == 1 and robot["owner_word_agreement"] is None
    assert claude["posture_agreement"] == 4 / 9 and claude["sit_called_down"] == 3 and claude["down_called_sit"] == 1
    assert claude["cant_tell_share"] == 0.1 and claude["owner_word_agreement"] == 0.5
    assert set(s["By camera_id"]) == {"imx708_wide"} and set(s["By ir_mode"]) == {"false"}
    page = http("GET", "/scores")
    assert page.status_code == 200 and "claude-sonnet-5-6" in page.text


def test_bursts_queue(ff):
    burst = add_burst(5, reason="tag", tag_text="spin")
    with db.db_connection() as conn:
        store.insert_burst_label(conn, burst, "claude", action="spun once", model="claude-sonnet-5-6")
        conn.commit()
    assert http("GET", "/queue?queue=bursts").json()["ids"] == [burst]
    d = http("GET", f"/burst/{burst}").json()
    assert (d["tag_text"], d["claude_action"], [f["burst_seq"] for f in d["frames"]]) == ("spin", "spun once", [0, 1, 2, 3, 4])
    assert http("POST", f"/burst/{burst}", json={"action": "spun twice"}).status_code == 200
    assert http("POST", f"/burst/{burst}", json={"action": " "}).status_code == 422
    assert http("GET", f"/burst/{burst}").json()["owner_action"] == "spun twice"


def test_import_and_c5_export(ff, tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.jpg").write_bytes(jpeg(1600, 1200, gps=True))
    (src / "b.png").write_bytes(jpeg(200, 100))
    (src / "notes.txt").write_text("x")
    assert import_folder.import_folder(src, "user_t1", "phone") == 2
    from PIL import Image
    got = rows("SELECT * FROM frame_sample")
    assert all((r["reason"], r["box"], r["label_state"], r["camera_id"]) == ("import", None, "pending", "phone") for r in got)
    sizes = set()
    for r in got:
        with Image.open(store.image_path(r["sample_id"])) as im:
            sizes.add(im.size)
            assert not im.getexif()
    assert sizes == {(1024, 768), (200, 100)}
    claude_label(got[0]["sample_id"])
    with db.db_connection() as conn:
        conn.execute("UPDATE frame_sample SET in_ruler = 1 WHERE sample_id = ?", (got[0]["sample_id"],))
        conn.commit()
    for which, n in (("ruler", 1), ("all", 2)):
        out = tmp_path / which
        assert export.export(which, out) == n
        lines = [json.loads(x) for x in (out / "labels.jsonl").read_text().splitlines()]
        assert len(lines) == n == len(list((out / "images").glob("*.jpg")))
        assert lines[0]["sample_id"] == got[0]["sample_id"] and lines[0]["labels"][0]["posture"] == "sit"


# ---------------------------------------------------------------- L4


@pytest.fixture()
def feed_robot(ff, robot, monkeypatch):
    """A robot that knows the two new commands."""
    robot.enabled, robot.refuse, robot.delays = False, None, {}

    async def answer(m):
        from app.routers import websocket as ws
        cmd, d = m["command"], m.get("data") or {}
        await asyncio.sleep(robot.delays.get(cmd, 0.01))
        ok, result, error = True, {}, None
        if robot.refuse:
            ok, error = False, robot.refuse
        elif cmd == "set_sleep":
            result = {"asleep": d["asleep"], "mode": "idle"}
        elif cmd == "set_frame_feed":
            robot.enabled = d["enabled"]
            result = {"frame_feed_enabled": robot.enabled}
        elif cmd == "tag_burst":
            burst = str(uuid.uuid4())
            for i in range(3):
                await api.handle_photo_upload(DEV, "user_t1", msg(reason="tag", tag_text=d["tag_text"], burst_id=burst,
                                                                  burst_seq=i), FakeWS())
            result = {"burst_id": burst, "frames_saved": 3}
        await ws._handle_robot_command_result(DEV, {"type": "command_result", "command_id": m["command_id"],
                                                    "command": cmd, "success": ok, "result": result, "error": error})
    monkeypatch.setattr(robot, "_answer", answer)
    return robot


def reason_of(co) -> str:
    with pytest.raises(HTTPException) as e:
        run(co)
    assert e.value.detail["refused"] is True
    return e.value.detail["reason"]


async def status() -> dict:
    from app.routers import event_store as routes
    return await routes.get_dog_status(ELSA, actor=app_actor())


async def report(**fields) -> None:
    from datetime import datetime, timezone
    from app.services import event_store
    await event_store.ingest_events([{"event_id": str(uuid.uuid4()), "type": "status", "dog_id": ELSA,
                                      "ts": datetime.now(timezone.utc).isoformat(),
                                      "data": {"mode": "idle", "battery": 80, **fields}}],
                                    device_id=DEV, user_id="user_t1", source="robot", notify=False, forward=False)


def test_d1_enable_and_status(feed_robot):
    async def go():
        feed_robot.connect()
        await report()
        assert (await status())["frame_feed_available"] is False
        assert await api.post_enabled({"enabled": True}, app_actor()) == {"frame_feed_enabled": True}
        await report(frame_feed_enabled=feed_robot.enabled, frame_feed_saved_today=4, frame_feed_sent_today=3, frame_feed_unsent=1)
        s = await status()
        assert (s["frame_feed_available"], s["frame_feed_enabled"], s["frame_feed_saved_today"], s["frame_feed_sent_today"]) == \
            (True, True, 4, 3)
    run(go())


def test_status_unchanged_when_flag_off(feed_robot, ff):
    async def go():
        feed_robot.connect()
        await report(frame_feed_enabled=True)
        on = await status()
        ff.frame_feed_enabled = False
        off = await status()
        assert not [k for k in off if k.startswith("frame_feed")]
        assert {k: v for k, v in on.items() if not k.startswith("frame_feed")} == off
        assert list(off) == [k for k in on if not k.startswith("frame_feed")]
    run(go())


def test_d2_offline_is_refused_and_never_resent(feed_robot):
    assert reason_of(api.post_enabled({"enabled": True}, app_actor())) == "robot_offline"

    async def back():
        feed_robot.connect()
        await asyncio.sleep(0.1)
    run(back())
    assert feed_robot.enabled is False and "set_frame_feed" not in feed_robot.commands()


def test_d3_tag_burst(feed_robot):
    async def go():
        feed_robot.connect()
        return await api.post_tag_burst({"tag_text": "  spin "}, app_actor())
    out = run(go())
    assert out["frames_saved"] == 3
    got = rows("SELECT * FROM frame_sample WHERE burst_id = ?", out["burst_id"])
    assert len(got) == 3 and {g["tag_text"] for g in got} == {"spin"}


def test_d4_invalid_tag_text_sends_nothing(feed_robot):
    for text in ("", "   ", "x" * 41, None, 5):
        async def go():
            feed_robot.connect()
            await api.post_tag_burst({"tag_text": text}, app_actor())
        assert reason_of(go()) == "invalid_tag_text"
    assert "tag_burst" not in feed_robot.commands()


def test_refusals(feed_robot, ff, monkeypatch):
    async def go(fn, body, actor=None):
        feed_robot.connect()
        return await fn(body, actor or app_actor())
    feed_robot.refuse = "rate_limited"
    assert reason_of(go(api.post_tag_burst, {"tag_text": "spin"})) == "rate_limited"
    feed_robot.refuse, feed_robot.respond = None, False
    monkeypatch.setattr(c, "FF_TAG_REPLY_TIMEOUT_S", 2.1)
    assert reason_of(go(api.post_tag_burst, {"tag_text": "spin"})) == "robot_timeout"
    assert reason_of(go(api.post_enabled, {"enabled": True})) == "robot_timeout"
    with pytest.raises(HTTPException) as e:
        run(go(api.post_enabled, {"enabled": True}, conn_actor()))
    assert e.value.status_code == 403
    ff.frame_feed_enabled = False
    sent = len(feed_robot.sent)
    assert reason_of(go(api.post_enabled, {"enabled": True})) == "feature_disabled"
    assert reason_of(go(api.post_tag_burst, {"tag_text": ""})) == "feature_disabled"
    assert len(feed_robot.sent) == sent


def post(robot, path, body, before=None):
    """The real HTTP route, signed in as the owner, with the robot online."""
    from app.auth import resolve_actor
    from app.main import app
    app.dependency_overrides[resolve_actor] = app_actor

    async def go():
        robot.connect()
        if before:
            before()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as h:
            return await h.post("/api/frame-feed" + path, json=body)
    try:
        return run(go())
    finally:
        app.dependency_overrides.pop(resolve_actor)


def test_real_robot_label_strings(ff):
    assert [store.local_posture(x) for x in ("stand", "sit", "lie", "spin")] == ["stand", "sit", "down", "moving"]


@pytest.mark.parametrize("path,body", [("/enabled", {"enabled": True}), ("/tag-burst", {"tag_text": "spin"})])
@pytest.mark.parametrize("reason", ["feature_disabled", "rate_limited", "invalid_tag_text"])
def test_robot_refusal_passes_through(feed_robot, path, body, reason):
    feed_robot.refuse = reason   # command_result {success: false, error: "<reason>"}
    r = post(feed_robot, path, body)
    assert r.status_code == 409 and r.json()["detail"]["refused"] is True and r.json()["detail"]["reason"] == reason


@pytest.mark.parametrize("body", [{}, *({"enabled": v} for v in (None, 1, 0, "true", "false", [], {}))])
def test_enabled_must_be_a_json_boolean(feed_robot, body):
    assert post(feed_robot, "/enabled", body).status_code == 422 and not feed_robot.commands()


def test_tag_wait_starts_after_the_wake(feed_robot, monkeypatch):
    from tests.test_sleep_wake import asleep_now
    monkeypatch.setattr(c, "FF_TAG_REPLY_TIMEOUT_S", 2.5)
    feed_robot.delays = {"set_sleep": 1.5, "tag_burst": 2.2}   # 3.7 s in all: more than the reply wait alone
    r = post(feed_robot, "/tag-burst", {"tag_text": "spin"}, before=lambda: asleep_now(feed_robot))
    assert r.status_code == 200 and r.json()["frames_saved"] == 3
    assert feed_robot.commands()[-2:] == ["set_sleep", "tag_burst"]


def test_label_source_is_stored_and_the_column_is_added_to_an_old_table(ff):
    with db.db_connection() as conn:   # the table as it was before 2026-12-27
        conn.execute("ALTER TABLE frame_sample DROP COLUMN label_source")
        conn.commit()
    store.init_tables()
    store.init_tables()
    want = {}
    for given, stored in (("pipeline", "pipeline"), ("frame_guess", "frame_guess"), ("junk", None), (["x"], None), (None, None)):
        m = msg(local_label="lie", local_conf=0.9, label_source=given)
        assert upload(m)["ok"]
        want[m["sample_id"]] = stored
    m = msg()   # a robot that does not send the field
    assert upload(m)["ok"]
    want[m["sample_id"]] = None
    assert {r["sample_id"]: r["label_source"] for r in rows("SELECT sample_id, label_source FROM frame_sample")} == want


def test_late_stills_go_to_the_main_event_of_a_double_drop(robot):
    from app.services import dog_identity, event_store
    evs = [{"event_id": f"t{i}", "type": "treat", "dog_id": ELSA, "ts": f"2026-12-26T10:00:0{i}Z",
            "data": {"source": "auto", "command_id": "c1", "evidence_id": "e1", **extra}}
           for i, extra in enumerate(({}, {"image_url": "/api/media/download/x.jpg"}, {}))]
    res = run(event_store.ingest_events(evs, device_id=DEV, user_id="user_t1", source="robot"))
    assert res["accepted"] == ["t0", "t1", "t2"]   # same ids inside: still three treats
    assert dog_identity._find_treat_event_for_evidence("e1") == "t1"


def test_sessions_counts_and_export_fields(ff, tmp_path):
    from frame_feed import counts
    from tests.conftest import BEZIK

    def at(t, **kw):
        return add(captured_at=f"2026-12-{t}Z", **kw)[0]
    a = at("27T02:10:00.000")                    # 26 Dec in New York
    b = at("27T02:39:00.000", burst_id="0" * 8 + "-0000-4000-8000-000000000001", burst_seq=0)
    b2 = at("27T02:39:00.200", burst_id="0" * 8 + "-0000-4000-8000-000000000001", burst_seq=1)
    d = at("27T03:09:01.000", dog_id=BEZIK)      # 30 min and 0.8 s later: a new session
    e = at("27T15:00:00.000", dog_id=None)
    for sid, posture in ((a, "stand"), (b, "down"), (b2, "down"), (d, "jumping")):
        claude_label(sid, posture)
    claude_label(a, "sit", model="claude-haiku-5-5")   # another model's answer is not used
    with db.db_connection() as conn:
        store.insert_frame_label(conn, d, "owner", posture="stand", confidence=1.0)
        conn.commit()
    got = counts.annotated()
    assert got[a]["session_id"] == got[b]["session_id"] == got[b2]["session_id"] == f"{DEV}_20261227T021000Z"
    assert len({got[x]["session_id"] for x in (a, d, e)}) == 3
    assert (got[a]["day"], got[e]["day"]) == ("2026-12-26", "2026-12-27")
    assert (got[a]["label"], got[a]["label_by"], got[d]["label"], got[d]["label_by"]) == ("stand", "claude", "stand", "owner")
    t = counts.tables(["user_t1"])
    assert (t["total"]["stand"], t["total"]["lie"], t["total"]["waiting"]) == ((2, 2), (2, 1), (1, 1))
    assert (t["days"], t["sessions"], len(t["by_dog"]), len(t["by_day"])) == (2, 3, 3, 3)
    assert counts.tables(["someone_else"])["total"]["stand"] == (0, 0)
    page = http("GET", "/counts")
    assert page.status_code == 200 and "<strong>2</strong> of 300" in page.text and "2 (1)" in page.text
    export.export("all", tmp_path / "x")
    lines = {r["sample_id"]: r for r in map(json.loads, (tmp_path / "x" / "labels.jsonl").read_text().splitlines())}
    assert lines[b]["session_id"] == got[a]["session_id"] and lines[b]["label"] == "down" and lines[e]["label"] is None
    assert lines[b]["dog_id"] == ELSA and lines[b]["labels"][0]["source"] == "claude"
