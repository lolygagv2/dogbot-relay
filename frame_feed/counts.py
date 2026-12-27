"""python -m frame_feed.counts

Progress toward a training set: labeled pictures per pose, dog and day. Also gives every sample its
session, day and pose for the export. Read-only."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from typing import Optional

SESSION_GAP = timedelta(minutes=30)
GOAL = 300
GROUPS = ("stand", "sit", "lie", "other", "cant_tell", "no_dog", "waiting", "unlabeled")
TITLES = {"stand": "Stand", "sit": "Sit", "lie": "Lie down", "other": "Other", "cant_tell": "Can't tell",
          "no_dog": "No dog", "waiting": "Waiting for Claude", "unlabeled": "Not labeled"}
_POSES = {"stand": "stand", "sit": "sit", "down": "lie", "cant_tell": "cant_tell"}   # every other posture: other


def annotated(owners: Optional[list[str]] = None) -> dict[str, dict]:
    """{sample_id: {session_id, day, dog_id, dog_name, burst_id, label, label_by, label_confidence, pose}}.
    label is the owner's newest answer, else Claude's (F7). A session is one robot's pictures with no gap
    over 30 minutes; day is the dog's local date. dog_id is the dog selected in the app, not a recognized one."""
    from app.database import db_connection, get_dog_by_id
    from app.config import get_settings
    from app.services import settings_service
    from frame_feed import store
    from zoneinfo import ZoneInfo
    where = f"WHERE owner_user_id IN ({','.join('?' * len(owners))})" if owners is not None else ""
    labels: dict[str, dict] = {"claude": {}, "owner": {}}
    with db_connection() as conn:
        samples = conn.execute("SELECT sample_id, device_id, owner_user_id, captured_at, dog_id, burst_id, label_state "
                               f"FROM frame_sample {where} ORDER BY owner_user_id, device_id, captured_at, rowid",
                               owners or []).fetchall()
        for r in conn.execute("SELECT sample_id, source, posture, confidence, dog_visible FROM frame_label "
                              "WHERE source = 'owner' OR (source = 'claude' AND model = ?) ORDER BY created_at, rowid",
                              (store.label_model(),)):
            labels[r["source"]][r["sample_id"]] = r   # oldest first, so the newest row wins
    dogs: dict[Optional[str], tuple] = {}
    out, last, session = {}, None, ""
    for s in samples:
        at, src = datetime.fromisoformat(s["captured_at"].replace("Z", "+00:00")), (s["owner_user_id"], s["device_id"])
        if last is None or last[0] != src or at - last[1] > SESSION_GAP:
            session = f"{s['device_id'] or 'import'}_{at:%Y%m%dT%H%M%SZ}"
        last = (src, at)
        dog = s["dog_id"]
        if dog not in dogs:
            found = get_dog_by_id(dog) if dog else None
            dogs[dog] = ((found or {}).get("name") or "Unknown dog",
                         settings_service.get_timezone(dog) if found else ZoneInfo(get_settings().default_timezone))
        lab = labels["owner"].get(s["sample_id"]) or labels["claude"].get(s["sample_id"])
        if lab is None:
            pose = "waiting" if s["label_state"] == "pending" else "unlabeled"
        else:
            pose = _POSES.get(lab["posture"], "other") if lab["dog_visible"] else "no_dog"
        out[s["sample_id"]] = {
            "session_id": session, "day": at.astimezone(dogs[dog][1]).date().isoformat(), "dog_id": dog,
            "dog_name": dogs[dog][0], "burst_id": s["burst_id"], "label": lab["posture"] if lab else None,
            "label_by": None if lab is None else "owner" if s["sample_id"] in labels["owner"] else "claude",
            "label_confidence": lab["confidence"] if lab else None, "pose": pose}
    return out


def tables(owners: Optional[list[str]] = None) -> dict:
    """totals and rows of {pose: (pictures, moments)}. A burst is one moment: its pictures are near duplicates."""
    pics: dict[tuple, dict[str, int]] = {}
    moments: dict[tuple, dict[str, set]] = {}
    days, sessions = set(), set()
    for sid, a in annotated(owners).items():
        days.add(a["day"])
        sessions.add(a["session_id"])
        for key in (("", "All", ""), ("dog", a["dog_name"], a["dog_id"] or ""), (a["day"], a["dog_name"], a["dog_id"] or "")):
            pics.setdefault(key, dict.fromkeys(GROUPS, 0))[a["pose"]] += 1
            moments.setdefault(key, {g: set() for g in GROUPS})[a["pose"]].add(a["burst_id"] or sid)

    def row(key: tuple) -> dict:
        return {g: (pics[key][g], len(moments[key][g])) for g in GROUPS} if key in pics else dict.fromkeys(GROUPS, (0, 0))
    return {"total": row(("", "All", "")), "days": len(days), "sessions": len(sessions),
            "by_dog": [(k[1], row(k)) for k in sorted(pics) if k[0] == "dog"],
            "by_day": [(k[0], k[1], row(k)) for k in sorted((k for k in pics if k[0] not in ("", "dog")), reverse=True)]}


def cell(v: tuple[int, int]) -> str:
    return f"{v[0]} ({v[1]})" if v[0] else "0"


def main() -> int:
    from frame_feed import store
    store.init_tables()
    t = tables()
    print(f"{t['days']} day(s), {t['sessions']} session(s). Pictures (separate moments):")
    line = "{:<12}{:<14}" + "{:>20}" * len(GROUPS)
    print(line.format("day", "dog", *(TITLES[g] for g in GROUPS)))
    for day, dog, r in [("all", "all", t["total"]), *(("all", d, r) for d, r in t["by_dog"]), *t["by_day"]]:
        print(line.format(day, dog[:13], *(cell(r[g]) for g in GROUPS)))
    print("Goal: " + ", ".join(f"{TITLES[g]} {t['total'][g][0]} of {GOAL}" for g in ("stand", "sit", "lie")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
