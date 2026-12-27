"""Frame Feed review pages (L3): HTTP Basic, only the owners in FRAME_REVIEW_OWNER_IDS. Every route is
404 while FRAME_FEED_ENABLED is 0 or any FRAME_REVIEW_* variable is unset."""
from __future__ import annotations

import html
import json
import random
import secrets
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import get_settings
from app.database import db_connection, get_user_dogs
from frame_feed import contract as c, counts, store

_NO_STORE = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}
_basic = HTTPBasic(auto_error=False)
_PAGE = Path(__file__).with_name("review.html")
QUEUE_MAX = 5000


def _owners(request: Request, cred: Optional[HTTPBasicCredentials] = Depends(_basic)) -> list[str]:
    s = get_settings()
    owners = [o.strip() for o in s.frame_review_owner_ids.split(",") if o.strip()]
    if not (s.frame_feed_enabled and s.frame_review_user and s.frame_review_password and owners):
        raise HTTPException(status_code=404)
    ok = cred is not None
    for given, want in ((cred.username if cred else "", s.frame_review_user),
                        (cred.password if cred else "", s.frame_review_password)):
        ok = secrets.compare_digest(given.encode(), want.encode()) and ok
    if not ok:
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": 'Basic realm="WIM-Z frame review"'})
    # The relay's CORS setup lets any site send credentialed requests; this page must not answer them.
    origin = request.headers.get("origin")
    if (origin and urlparse(origin).netloc != request.headers.get("host")) or \
            (request.headers.get("sec-fetch-site") == "cross-site" and request.headers.get("sec-fetch-mode") != "navigate"):
        raise HTTPException(status_code=403)
    return owners


router = APIRouter(prefix="/frame-feed/review", include_in_schema=False)


def _in(values: list) -> str:
    return f"({','.join('?' * len(values))})"


def _sample(conn, owners: list[str], sample_id: str) -> dict:
    r = conn.execute(f"SELECT * FROM frame_sample WHERE sample_id = ? AND owner_user_id IN {_in(owners)}",
                     (sample_id, *owners)).fetchone()
    if not r:
        raise HTTPException(status_code=404)
    return store.sample_dict(r)


def _burst(conn, owners: list[str], burst_id: str) -> list[dict]:
    rows = conn.execute(f"SELECT * FROM frame_sample WHERE burst_id = ? AND owner_user_id IN {_in(owners)} "
                        "ORDER BY burst_seq", (burst_id, *owners)).fetchall()
    if not rows:
        raise HTTPException(status_code=404)
    return [store.sample_dict(r) for r in rows]


# ---------------------------------------------------------------- pages


@router.get("")
def page(queue: str = Query(default="ruler", pattern="^(ruler|all|bursts)$"), owners: list[str] = Depends(_owners)):
    dogs = {d.get("id") or d.get("dog_id"): d.get("name") for o in owners for d in get_user_dogs(o)}
    cfg = json.dumps({"queue": queue, "postures": c.POSTURES, "signals": c.SIGNALS, "ownerWords": c.OWNER_WORDS,
                      "dogs": [{"id": k, "name": v} for k, v in dogs.items()]}).replace("<", "\\u003c")
    return HTMLResponse(_PAGE.read_text().replace("__CONFIG__", cfg), headers=_NO_STORE)


@router.get("/queue")
def queue_items(queue: str = Query(pattern="^(ruler|all|bursts)$"), owners: list[str] = Depends(_owners)):
    own = f"owner_user_id IN {_in(owners)}"
    done = "EXISTS (SELECT 1 FROM frame_label l WHERE l.sample_id = s.sample_id AND l.source = 'owner')"
    with db_connection() as conn:
        total, checked = conn.execute(f"SELECT COUNT(*), COALESCE(SUM({done}), 0) FROM frame_sample s "
                                      f"WHERE in_ruler = 1 AND {own}", owners).fetchone()
        if queue == "ruler":
            q = f"SELECT sample_id FROM frame_sample s WHERE in_ruler = 1 AND {own} ORDER BY {done}, received_at, rowid"
        elif queue == "all":
            q = f"SELECT sample_id FROM frame_sample s WHERE {own} ORDER BY received_at DESC, rowid DESC LIMIT {QUEUE_MAX}"
        else:
            q = f"SELECT burst_id FROM frame_sample s WHERE burst_id IS NOT NULL AND {own} GROUP BY burst_id " \
                f"ORDER BY MAX(received_at) DESC LIMIT {QUEUE_MAX}"
        ids = [r[0] for r in conn.execute(q, owners)]
    return {"ids": ids, "ruler_total": total, "ruler_done": checked}


# ---------------------------------------------------------------- one sample


@router.get("/image/{sample_id}")
def image(sample_id: str, owners: list[str] = Depends(_owners)):
    with db_connection() as conn:
        s = _sample(conn, owners, sample_id)
    p = store.image_path(s["sample_id"])
    if not p.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


_LABEL_KEYS = ("dog_visible", "dog_count", "posture", "signals", "owner_word", "note", "seen_dog_id")


@router.get("/sample/{sample_id}")
def sample(sample_id: str, owners: list[str] = Depends(_owners)):
    """The starting values: the owner's own last answer, else Claude's. The robot's label is not sent
    until the sample has been checked."""
    with db_connection() as conn:
        s = _sample(conn, owners, sample_id)
        owner_row = store.latest_label(conn, sample_id, "owner")
        start = store.chosen_label(conn, sample_id) or store.latest_label(conn, sample_id, "claude")
    out = {k: s[k] for k in ("sample_id", "captured_at", "reason", "camera_id", "ir_mode", "in_ruler")}
    out.update(checked=bool(owner_row), start={k: start[k] for k in _LABEL_KEYS} if start else None)
    if owner_row:
        out.update(local_label=s["local_label"], local_conf=s["local_conf"])
    return out


@router.post("/sample/{sample_id}")
def save_sample(sample_id: str, body: dict = Body(...), owners: list[str] = Depends(_owners)):
    signals, note, dog, count = (body.get(k) for k in ("signals", "note", "seen_dog_id", "dog_count"))
    if body.get("posture") not in c.POSTURES or body.get("owner_word") not in c.OWNER_WORDS or \
            not isinstance(body.get("dog_visible"), bool) or not isinstance(signals, list) or \
            any(x not in c.SIGNALS for x in signals) or not isinstance(note or "", str):
        raise HTTPException(status_code=422, detail="bad label")
    visible = body["dog_visible"]
    with db_connection() as conn:
        s = _sample(conn, owners, sample_id)
        if dog is not None and dog not in {d.get("id") or d.get("dog_id") for d in get_user_dogs(s["owner_user_id"])}:
            raise HTTPException(status_code=422, detail="not a dog of this account")
        store.insert_frame_label(
            conn, sample_id, "owner", posture=body["posture"], confidence=1.0, dog_visible=visible,
            dog_count=0 if not visible else count if type(count) is int and count > 0 else 1,
            signals=dict.fromkeys(signals), owner_word=body["owner_word"], seen_dog_id=dog, note=note or "")
        conn.commit()
    return {"ok": True, "local_label": s["local_label"], "local_conf": s["local_conf"]}


# ---------------------------------------------------------------- ruler


def pick_ruler(rows: list[dict], n: int, rng: random.Random) -> list[str]:
    """n samples at random, as even as the data allows across (camera_id, ir_mode). For a burst only the
    labeled sample nearest burst_seq 5 qualifies."""
    best: dict[str, dict] = {}
    for r in rows:
        if r["burst_id"] and r["reason"] in ("cue", "treat", "bark"):
            b = best.get(r["burst_id"])
            if b is None or (abs(r["burst_seq"] - 5), r["burst_seq"]) < (abs(b["burst_seq"] - 5), b["burst_seq"]):
                best[r["burst_id"]] = r
    groups: dict[tuple, list[str]] = {}
    for r in [*(r for r in rows if not r["burst_id"]), *best.values()]:
        if not r["in_ruler"]:
            groups.setdefault((r["camera_id"], r["ir_mode"]), []).append(r["sample_id"])
    for g in groups.values():
        rng.shuffle(g)
    out: list[str] = []
    while len(out) < n and any(groups.values()):
        turn = [g for g in groups.values() if g]
        rng.shuffle(turn)
        out += [g.pop() for g in turn[:n - len(out)]]
    return out


@router.post("/ruler")
def grow_ruler(body: dict = Body(...), owners: list[str] = Depends(_owners)):
    """{"action": "build"}: 400, only while the ruler is empty. {"action": "add"}: 100 more."""
    action = body.get("action")
    if action not in ("build", "add"):
        raise HTTPException(status_code=422, detail="bad action")
    with db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        have = conn.execute(f"SELECT COUNT(*) FROM frame_sample WHERE in_ruler = 1 AND owner_user_id IN {_in(owners)}",
                            owners).fetchone()[0]
        if action == "build" and have:
            raise HTTPException(status_code=409, detail="the ruler already exists")
        rows = [dict(r) for r in conn.execute(
            f"""SELECT sample_id, burst_id, burst_seq, reason, camera_id, ir_mode, in_ruler FROM frame_sample s
                WHERE owner_user_id IN {_in(owners)} AND EXISTS (SELECT 1 FROM frame_label l
                    WHERE l.sample_id = s.sample_id AND l.source = 'claude' AND l.model = ?)""",
            (*owners, store.label_model()))]
        ids = pick_ruler(rows, c.FF_RULER_SIZE if action == "build" else 100, random.SystemRandom())
        conn.executemany("UPDATE frame_sample SET in_ruler = 1 WHERE sample_id = ?", [(i,) for i in ids])
        conn.commit()
    return {"added": len(ids), "ruler_total": have + len(ids)}


# ---------------------------------------------------------------- bursts


@router.get("/burst/{burst_id}")
def burst(burst_id: str, owners: list[str] = Depends(_owners)):
    with db_connection() as conn:
        frames = _burst(conn, owners, burst_id)
        q = "SELECT action FROM burst_label WHERE burst_id = ? AND source = ? ORDER BY created_at DESC, rowid DESC LIMIT 1"
        claude, owner = (conn.execute(q, (burst_id, src)).fetchone() for src in ("claude", "owner"))
    return {"burst_id": burst_id, "reason": frames[0]["reason"], "tag_text": frames[0]["tag_text"],
            "captured_at": frames[0]["captured_at"],
            "frames": [{"sample_id": f["sample_id"], "burst_seq": f["burst_seq"]} for f in frames],
            "claude_action": claude["action"] if claude else None, "owner_action": owner["action"] if owner else None}


@router.post("/burst/{burst_id}")
def save_burst(burst_id: str, body: dict = Body(...), owners: list[str] = Depends(_owners)):
    action = body.get("action")
    action = action.strip() if isinstance(action, str) else ""
    if not 1 <= len(action) <= c.ACTION_MAX_CHARS:
        raise HTTPException(status_code=422, detail=f"action must be 1 to {c.ACTION_MAX_CHARS} characters")
    with db_connection() as conn:
        _burst(conn, owners, burst_id)
        store.insert_burst_label(conn, burst_id, "owner", action=action)
        conn.commit()
    return {"ok": True}


# ---------------------------------------------------------------- scores


def compute_scores(owners: list[str]) -> dict[str, dict[str, list[dict]]]:
    """{section: {group: [row per source]}} over the checked ruler samples, newest row per source."""
    with db_connection() as conn:
        rows = conn.execute(
            f"""SELECT l.*, s.camera_id, s.ir_mode FROM frame_label l JOIN frame_sample s ON s.sample_id = l.sample_id
                WHERE s.in_ruler = 1 AND s.owner_user_id IN {_in(owners)} ORDER BY l.created_at, l.rowid""",
            owners).fetchall()
    truth, answers, info = {}, {}, {}
    for r in rows:   # oldest first, so the newest row wins
        info[r["sample_id"]] = r
        if r["source"] == "owner":
            truth[r["sample_id"]] = r
        else:
            answers.setdefault("robot" if r["source"] == "robot" else r["model"], {})[r["sample_id"]] = r

    def table(ids: set[str]) -> list[dict]:
        out = []
        for name in sorted(answers, key=lambda k: (k != "robot", k)):
            pairs = [(truth[i], a) for i, a in answers[name].items() if i in ids]
            if not pairs:
                continue
            clear = [(t, a) for t, a in pairs if t["posture"] != "cant_tell"]

            def count(t_posture: str, a_posture: str) -> int:
                return sum(t["posture"] == t_posture and a["posture"] == a_posture for t, a in pairs)
            out.append({"source": name, "n": len(pairs),
                        "posture_agreement": sum(t["posture"] == a["posture"] for t, a in clear) / len(clear) if clear else None,
                        "sit_called_down": count("sit", "down"), "down_called_sit": count("down", "sit"),
                        "cant_tell_share": sum(a["posture"] == "cant_tell" for _, a in pairs) / len(pairs),
                        # the robot has no owner_word to compare
                        "owner_word_agreement": None if name == "robot" else
                        sum(t["owner_word"] == a["owner_word"] for t, a in pairs) / len(pairs)})
        return out

    def split(key: str, name: Any) -> dict[str, list[dict]]:
        groups: dict[str, set[str]] = {}
        for i in truth:
            groups.setdefault(name(info[i][key]), set()).add(i)
        return {g: table(groups[g]) for g in sorted(groups)}

    return {"All": {"": table(set(truth))}, "By camera_id": split("camera_id", lambda v: v or "unknown"),
            "By ir_mode": split("ir_mode", lambda v: {None: "unknown", 0: "false", 1: "true"}[v])}


@router.get("/scores")
def scores(owners: list[str] = Depends(_owners)):
    def pct(v: Optional[float]) -> str:
        return "–" if v is None else f"{v * 100:.0f}%"

    parts = []
    for section, groups in compute_scores(owners).items():
        parts.append(f"<h2>{html.escape(section)}</h2>")
        for group, rows in groups.items():
            body = "".join(
                f"<tr><td>{html.escape(str(r['source']))}</td><td>{r['n']}</td><td>{pct(r['posture_agreement'])}</td>"
                f"<td>{r['sit_called_down']}</td><td>{r['down_called_sit']}</td><td>{pct(r['cant_tell_share'])}</td>"
                f"<td>{pct(r['owner_word_agreement'])}</td></tr>" for r in rows)
            parts.append((f"<h3>{html.escape(group)}</h3>" if group else "") + (
                "<table><tr><th>source</th><th>n</th><th>posture agreement</th><th>sit called down</th>"
                f"<th>down called sit</th><th>cant_tell</th><th>owner_word agreement</th></tr>{body}</table>"
                if rows else "<p>No checked ruler samples yet.</p>"))
    return HTMLResponse(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
        "<title>Frame Feed scores</title><style>body{font:16px system-ui;margin:24px;max-width:1000px;color:#1b1f24}"
        "table{border-collapse:collapse;width:100%}th,td{text-align:right;padding:8px 10px;border-bottom:1px solid #d5dae0}"
        "th:first-child,td:first-child{text-align:left}h2{margin-top:32px}</style></head><body>"
        "<p><a href='/frame-feed/review?queue=ruler'>Back to review</a></p><h1>Scores on the ruler set</h1>"
        + "".join(parts) + "</body></html>", headers=_NO_STORE)


# ---------------------------------------------------------------- counts


@router.get("/counts")
def counts_page(owners: list[str] = Depends(_owners)):
    """Labeled pictures per pose, dog and day, against the goal for a first training run."""
    t = counts.tables(owners)

    def table(heads: list[str], rows: list[tuple]) -> str:
        head = "".join(f"<th>{html.escape(h)}</th>" for h in [*heads, *(counts.TITLES[g] for g in counts.GROUPS)])
        body = "".join("<tr>" + "".join(f"<td>{html.escape(str(x))}</td>" for x in [*r[:-1], *(counts.cell(r[-1][g]) for g in counts.GROUPS)])
                       + "</tr>" for r in rows)
        return f"<div class='wide'><table><tr>{head}</tr>{body}</table></div>"
    goals = "".join(f"<p><label>{counts.TITLES[g]}: <strong>{t['total'][g][0]}</strong> of {counts.GOAL} "
                    f"<progress max='{counts.GOAL}' value='{min(t['total'][g][0], counts.GOAL)}'></progress></label></p>"
                    for g in ("stand", "sit", "lie"))
    return HTMLResponse(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
        "<title>Frame Feed counts</title><style>body{font:16px system-ui;margin:24px;max-width:1100px;color:#1b1f24}"
        ".wide{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:right;padding:8px 10px;"
        "border-bottom:1px solid #d5dae0;white-space:nowrap}th:first-child,td:first-child{text-align:left}"
        "h2{margin-top:32px}</style></head><body><p><a href='/frame-feed/review?queue=ruler'>Back to review</a></p>"
        f"<h1>Labeled pictures</h1>{goals}<p>{t['days']} day(s), {t['sessions']} session(s). In brackets: separate "
        "moments. Pictures from one tag look nearly the same, so moments matter as much as pictures.</p>"
        "<h2>By dog</h2>" + table(["Dog"], [("All", t["total"]), *t["by_dog"]])
        + "<h2>By day</h2>" + table(["Day", "Dog"], t["by_day"])
        + "<p>The dog is the one selected in the app when the picture was taken.</p></body></html>", headers=_NO_STORE)
