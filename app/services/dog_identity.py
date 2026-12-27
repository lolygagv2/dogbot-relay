"""Dog Identity v1 (contract 1.0, 2026-12-01): evidence stills, attribution, identity card, override mirror.

Everything here is behind DOG_IDENTITY_ENABLED (Settings.dog_identity_enabled, default off). With the
flag off no caller reaches this module except through `enabled()` checks, so today's payloads are
unchanged. The relay never calls an AI model for this feature: the owner's own assistant does the
looking and deciding through the MCP tools; this module only stores, links, validates and computes.

Contract names are used exactly (C1-C15). Shared by the relay routes (app/routers/dog_identity.py),
the event store / summaries (app/services/event_store.py) and the MCP tools (same SQLite file).
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from fastapi import HTTPException

from app.config import get_settings
from app.database import db_connection, get_dog_by_id, get_dog_owner, get_user_dog_role, get_user_dogs

logger = logging.getLogger(__name__)

# ---- C13 constants -------------------------------------------------------------------------------
EVIDENCE_OFFSETS_S = (0.0, 2.0, 5.0)
EVIDENCE_LONG_EDGE_PX = 1024
JPEG_QUALITY = 85
OVERRIDE_MIN_MINUTES = 5
OVERRIDE_MAX_MINUTES = 720
OVERRIDE_DEFAULT_MINUTES = 60
OVERRIDE_REASON_MAX_CHARS = 120
SCAN_MIN_INTERVAL_S = 30
SCAN_REPLY_TIMEOUT_S = 20
NAME_CALL_MAX_PER_MIN = 3
ATTRIBUTION_MIN_CONFIDENCE = 0.80
ATTRIBUTION_NOTE_MAX_CHARS = 200
ATTRIBUTION_MAX_PER_DAY_PER_ASSISTANT = 200
MARKS_MAX_CHARS = 500
REFERENCE_MAX_PER_DOG = 6
REFERENCE_STORE_LONG_EDGE_PX = 1024
REFERENCE_SERVE_LONG_EDGE_PX = 768
UNREVIEWED_WINDOW_DAYS = 7
UNREVIEWED_MIN_AGE_S = 20

PHOTO_KINDS = ("treat_evidence", "event_still", "snapshot", "scan_crop", "reference")
PHOTO_TTL_S = {"treat_evidence": 7 * 24 * 3600, "event_still": 24 * 3600, "snapshot": 24 * 3600,
               "scan_crop": 24 * 3600}           # reference: never expires
UNLINKED_EVIDENCE_MAX_AGE_S = 24 * 3600
OUTCOMES = ("eaten", "eaten_unknown_dog", "not_eaten", "cant_tell")
ACTIVE_DOG_SOURCES = ("override", "session", "owner_selected", "none")
OVERRIDE_FIELDS = ("override_id", "override_dog_id", "override_expires_at", "override_set_by", "override_reason",
                   "active_dog_id", "active_dog_source")
TREAT_READ_FIELDS = ("intended_for_dog_id", "eaten_outcome", "eaten_by_dog_id", "eaten_confidence", "eaten_source",
                     "effective_dog_id", "photo_count")
IDENTITY_EVENT_TYPES = ("dog_override", "dog_scan", "name_call")
# Relay -> robot command names. The name call goes out as `name_call` (Morgan, 2026-12-01: the app
# already sends the robot a `call_dog` frame with another meaning); the MCP tool is still call_dog.
IDENTITY_COMMANDS = ("set_dog_override", "clear_dog_override", "scan_for_dogs", "look_at", "name_call")
NAME_CALL_SLOT_PREFIX = "name_call_"


def enabled() -> bool:
    return bool(get_settings().dog_identity_enabled)


def uuid7() -> str:
    """RFC 9562 UUIDv7: 48-bit unix ms, version 7, 74 random bits."""
    ms = int(time.time() * 1000)
    rand = int.from_bytes(secrets.token_bytes(10), "big")
    rand_a, rand_b = rand >> 68 & 0xFFF, rand & ((1 << 62) - 1)
    n = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    h = f"{n:032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def iso_ms(dt: datetime) -> str:
    """ISO-8601 UTC with milliseconds and a trailing Z (C3 example 2026-12-01T20:40:00.000Z)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def refusal(reason: str, status: int = 409, **extra: Any) -> HTTPException:
    """C12 refusal: the relay's usual {detail: {code}} plus refused / reason, so the app sees
    {refused: true, reason} and RelayClient turns it into {ok: false, refused: true, reason}."""
    return HTTPException(status_code=status, detail={"code": reason, "refused": True, "reason": reason, **extra})


def require_enabled() -> None:
    if not enabled():
        raise refusal("feature_disabled", 403)


# ---- ownership (the standard not-found results) --------------------------------------------------

def user_can_see_dog(user_id: str, dog_id: str) -> bool:
    return bool(dog_id and get_dog_by_id(dog_id) and get_user_dog_role(user_id, dog_id))


def same_account(dog_a: str, dog_b: str) -> bool:
    oa = get_dog_owner(dog_a)
    return bool(oa) and oa == get_dog_owner(dog_b)


def account_dog_ids(user_id: str) -> list[str]:
    return [d.get("id") or d.get("dog_id") for d in get_user_dogs(user_id)]


def _event_row(event_id: str) -> Optional[dict]:
    from app.database import get_event
    return get_event(event_id) if event_id else None


def event_for_user(event_id: str, user_id: str) -> Optional[dict]:
    """The event if the signed-in user can see its dog, else None (callers answer event_not_found)."""
    ev = _event_row(event_id)
    if not ev or not ev.get("dog_id") or not get_user_dog_role(user_id, ev["dog_id"]):
        return None
    return ev


# ---- photo store (L1) ----------------------------------------------------------------------------

def photos_dir() -> Path:
    s = get_settings()
    d = Path(s.media_storage_dir).parent / "photos" if s.media_storage_dir else \
        Path(__file__).parent.parent.parent / "data" / "photos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _photo_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["ir_mode"] = None if d.get("ir_mode") is None else bool(d["ir_mode"])
    try:
        d["detections"] = json.loads(d["detections"]) if d.get("detections") else []
    except ValueError:
        d["detections"] = []
    return d


def get_photo(photo_id: str) -> Optional[dict]:
    with db_connection() as conn:
        r = conn.execute("SELECT * FROM photo WHERE photo_id = ?", (photo_id,)).fetchone()
    return _photo_dict(r) if r else None


def photo_expired(photo: dict) -> bool:
    if photo["kind"] == "reference":
        return not (photos_dir() / photo["file"]).is_file()
    if photo.get("expires_at") and photo["expires_at"] < _now().isoformat():
        return True
    from app.services import media_files
    return media_files.resolve(photo["file"]) is None


def photo_path(photo: dict) -> Optional[Path]:
    if photo["kind"] == "reference":
        p = photos_dir() / photo["file"]
        return p if p.is_file() else None
    if photo_expired(photo):
        return None
    from app.services import media_files
    return media_files.resolve(photo["file"])


def photo_bytes(photo: dict, long_edge: Optional[int] = None) -> Optional[bytes]:
    p = photo_path(photo)
    if not p:
        return None
    raw = p.read_bytes()
    return resize_jpeg(raw, long_edge) if long_edge else raw


def photo_url(photo_id: str) -> str:
    """Absolute image address (like a notification still: unguessable id, no sign-in needed)."""
    return f"{get_settings().public_base_url.rstrip('/')}/api/photos/{photo_id}.jpg"


def _int_or_none(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float_or_none(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clean_detections(raw: Any) -> list[dict]:
    out = []
    for b in raw if isinstance(raw, list) else []:
        if not isinstance(b, dict):
            continue
        box = {k: _float_or_none(b.get(k)) for k in ("x", "y", "w", "h", "conf")}
        if None in box.values():
            continue
        out.append(box)
    return out[:12]


def _store_image_bytes(device_id: str, raw: bytes) -> str:
    """A still sent inline (base64) instead of uploaded first: saved in the media store."""
    from app.services import media_files
    name = f"{device_id}_{secrets.token_hex(4)}.jpg"
    (media_files.media_dir() / name).write_bytes(raw)
    return name


def store_photo_upload(device_id: str, owner_user_id: Optional[str], msg: dict) -> dict:
    """photo_upload (C4/C7 wire) from a robot. Returns {ok, photo_id, duplicate} or {ok: False, error}.

    The image arrives the same way a take_photo snapshot does: the robot uploads the JPEG to
    POST /api/media/upload and sends its download URL as image_url (base64 `image` is also accepted).
    De-duplicated on (kind, evidence_id or scan_id, index)."""
    from app.services import media_files
    kind = msg.get("kind")
    if kind not in ("treat_evidence", "scan_crop"):
        return {"ok": False, "error": "bad_kind"}
    group = msg.get("evidence_id") if kind == "treat_evidence" else msg.get("scan_id")
    index = _int_or_none(msg.get("index"))
    if not isinstance(group, str) or not group.strip() or index is None:
        return {"ok": False, "error": "missing_id_or_index"}
    if kind == "treat_evidence" and index not in (0, 1, 2):
        return {"ok": False, "error": "bad_index"}
    group = group.strip()[:64]
    with db_connection() as conn:
        dup = conn.execute("SELECT photo_id FROM photo WHERE kind = ? AND group_id = ? AND photo_index = ?",
                           (kind, group, index)).fetchone()
    if dup:
        return {"ok": True, "photo_id": dup["photo_id"], "duplicate": True}
    name = media_files.filename_from_url(msg.get("image_url"))
    if name and not name.startswith(f"{device_id}_"):
        return {"ok": False, "error": "image_not_from_this_robot"}
    if not name and isinstance(msg.get("image"), str):
        try:
            name = _store_image_bytes(device_id, base64.b64decode(msg["image"], validate=False))
        except (ValueError, OSError):
            return {"ok": False, "error": "bad_image"}
    if not name or not media_files.resolve(name):
        return {"ok": False, "error": "image_not_found"}
    ttl = PHOTO_TTL_S[kind]
    media_files.pin_media(name, ttl)
    now = _now()
    photo_id = uuid7()
    event_id = _find_treat_event_for_evidence(group) if kind == "treat_evidence" else None
    ir = msg.get("ir_mode")
    try:
        with db_connection() as conn:
            conn.execute(
                """INSERT INTO photo (photo_id, kind, owner_user_id, device_id, group_id, photo_index, file, event_id,
                       offset_ms, light_level, ir_mode, pan_deg, tilt_deg, detections, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (photo_id, kind, owner_user_id, device_id, group, index, name, event_id,
                 _int_or_none(msg.get("offset_ms")), _int_or_none(msg.get("light_level")),
                 None if ir is None else int(bool(ir)), _float_or_none(msg.get("pan_deg")),
                 _float_or_none(msg.get("tilt_deg")), json.dumps(_clean_detections(msg.get("detections"))),
                 now.isoformat(), (now + timedelta(seconds=ttl)).isoformat()))
            conn.commit()
    except sqlite3.IntegrityError:   # a concurrent repeat
        return {"ok": True, "photo_id": None, "duplicate": True}
    if event_id:
        _mark_event_day_dirty(event_id)
    logger.info(f"[IDENTITY] {device_id} {kind} {group}#{index} -> {photo_id} ({name})"
                f"{' linked ' + event_id if event_id else ''}")
    return {"ok": True, "photo_id": photo_id, "duplicate": False}


def _find_treat_event_for_evidence(evidence_id: str) -> Optional[str]:
    """A double drop sends one event per treat with the same evidence_id: the stills belong to the main
    one, which carries the photo, else to the first."""
    with db_connection() as conn:
        r = conn.execute("SELECT event_id FROM events WHERE type = 'treat' AND json_extract(data, '$.evidence_id') = ? "
                         "ORDER BY json_extract(data, '$.image_url') IS NULL, ts LIMIT 1", (evidence_id,)).fetchone()
    return r["event_id"] if r else None


def link_treat_event(event_id: str, evidence_id: Any) -> int:
    """A treat event arrived with data.evidence_id: link the stills already held for it."""
    if not isinstance(evidence_id, str) or not evidence_id.strip():
        return 0
    with db_connection() as conn:
        n = conn.execute("UPDATE photo SET event_id = ? WHERE kind = 'treat_evidence' AND group_id = ? "
                         "AND event_id IS NULL", (event_id, evidence_id.strip()[:64])).rowcount
        conn.commit()
    return n


def register_snapshot(file_name: str, owner_user_id: Optional[str], device_id: Optional[str]) -> Optional[str]:
    """take_photo: give the snapshot a photo_id (kind snapshot, the existing 24 h life). Idempotent per file."""
    from app.services import media_files
    if not file_name or not media_files.resolve(file_name):
        return None
    with db_connection() as conn:
        r = conn.execute("SELECT photo_id FROM photo WHERE kind = 'snapshot' AND file = ?", (file_name,)).fetchone()
        if r:
            return r["photo_id"]
        now = _now()
        photo_id = uuid7()
        conn.execute("""INSERT INTO photo (photo_id, kind, owner_user_id, device_id, file, created_at, expires_at)
                        VALUES (?, 'snapshot', ?, ?, ?, ?, ?)""",
                     (photo_id, owner_user_id, device_id, file_name, now.isoformat(),
                      (now + timedelta(seconds=PHOTO_TTL_S["snapshot"])).isoformat()))
        conn.commit()
    return photo_id


def photo_counts(event_ids: Iterable[str]) -> dict[str, int]:
    ids = [e for e in set(event_ids) if e]
    if not ids:
        return {}
    out: dict[str, int] = {}
    with db_connection() as conn:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in conn.execute(f"SELECT event_id, COUNT(*) AS n FROM photo WHERE kind = 'treat_evidence' "
                                  f"AND event_id IN ({','.join('?' * len(chunk))}) GROUP BY event_id", chunk):
                out[r["event_id"]] = int(r["n"])
    return out


def evidence_stills(event_id: str) -> list[dict]:
    with db_connection() as conn:
        rows = conn.execute("SELECT * FROM photo WHERE kind = 'treat_evidence' AND event_id = ? ORDER BY photo_index",
                            (event_id,)).fetchall()
    return [_photo_dict(r) for r in rows]


def expire_photos() -> dict:
    """Delete expired photos of every kind except reference, and treat stills still unlinked after
    24 h (rows and their media files)."""
    from app.services import media_files
    now = _now()
    cutoff_unlinked = (now - timedelta(seconds=UNLINKED_EVIDENCE_MAX_AGE_S)).isoformat()
    with db_connection() as conn:
        rows = conn.execute(
            """SELECT photo_id, file FROM photo WHERE kind != 'reference' AND
                 (expires_at < ? OR (kind = 'treat_evidence' AND event_id IS NULL AND created_at < ?))""",
            (now.isoformat(), cutoff_unlinked)).fetchall()
        for r in rows:
            conn.execute("DELETE FROM photo WHERE photo_id = ?", (r["photo_id"],))
        conn.commit()
    for r in rows:
        p = media_files.media_dir() / os.path.basename(r["file"])
        p.unlink(missing_ok=True)
        p.with_name(p.name + ".ttl").unlink(missing_ok=True)
    if rows:
        logger.info(f"[IDENTITY] expired {len(rows)} photo(s)")
    return {"deleted": len(rows)}


# ---- images --------------------------------------------------------------------------------------

def reencode_jpeg(raw: bytes, long_edge: int = REFERENCE_STORE_LONG_EDGE_PX) -> bytes:
    """JPEG quality 85, long edge <= long_edge (downscale only), orientation applied, no EXIF at all."""
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
    except Exception as e:
        raise refusal("bad_image", 422) from e
    if max(img.size) > long_edge:
        img.thumbnail((long_edge, long_edge), Image.LANCZOS)
    clean = Image.new("RGB", img.size)     # pixels only: no EXIF, GPS, ICC or comments carried over
    clean.paste(img)
    out = io.BytesIO()
    clean.save(out, format="JPEG", quality=JPEG_QUALITY)
    return out.getvalue()


def resize_jpeg(raw: bytes, long_edge: int) -> bytes:
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(raw))
        if max(img.size) <= long_edge:
            return raw
        img = img.convert("RGB")
        img.thumbnail((long_edge, long_edge), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=JPEG_QUALITY)
        return out.getvalue()
    except Exception:
        return raw


# ---- attribution (L3, C5) ------------------------------------------------------------------------

def _attribution_rows(event_ids: Iterable[str]) -> dict[str, list[dict]]:
    ids = [e for e in set(event_ids) if e]
    out: dict[str, list[dict]] = {}
    if not ids:
        return out
    with db_connection() as conn:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in conn.execute(f"SELECT * FROM treat_attribution WHERE event_id IN ({','.join('?' * len(chunk))}) "
                                  f"ORDER BY created_at, rowid", chunk):
                out.setdefault(r["event_id"], []).append(dict(r))
    return out


def chosen_row(rows: list[dict]) -> Optional[dict]:
    """C5: the newest owner row; else the newest assistant row with confidence >= 0.80; else none.
    `rows` oldest first (created_at, insertion order)."""
    owner = [r for r in rows if r["source"] == "owner"]
    if owner:
        return owner[-1]
    sure = [r for r in rows if r["source"] == "assistant" and float(r["confidence"]) >= ATTRIBUTION_MIN_CONFIDENCE]
    return sure[-1] if sure else None


def effective_dog_id(intended_for_dog_id: Optional[str], chosen: Optional[dict]) -> Optional[str]:
    """C5: eaten -> eaten_by_dog_id; eaten_unknown_dog / not_eaten -> null; cant_tell / none -> intended."""
    if chosen is None or chosen["outcome"] == "cant_tell":
        return intended_for_dog_id
    if chosen["outcome"] == "eaten":
        return chosen["eaten_by_dog_id"]
    return None


def treat_fields(ev: dict, rows: Optional[list[dict]] = None, count: Optional[int] = None) -> dict:
    """The 7 read fields (C5) for one treat event."""
    if rows is None:
        rows = _attribution_rows([ev["event_id"]]).get(ev["event_id"], [])
    if count is None:
        count = photo_counts([ev["event_id"]]).get(ev["event_id"], 0)
    ch = chosen_row(rows)
    intended = ev.get("dog_id")
    return {
        "intended_for_dog_id": intended,
        "eaten_outcome": ch["outcome"] if ch else None,
        "eaten_by_dog_id": ch["eaten_by_dog_id"] if ch else None,
        "eaten_confidence": float(ch["confidence"]) if ch else None,
        "eaten_source": ch["source"] if ch else None,
        "effective_dog_id": effective_dog_id(intended, ch),
        "photo_count": count,
    }


def annotate_treats(events: list[dict]) -> list[dict]:
    """Add the 7 fields (and has_photo) to every treat event in a list, in place. Other types unchanged."""
    treats = [e for e in events if e.get("type") == "treat"]
    if not treats:
        return events
    ids = [e["event_id"] for e in treats]
    rows, counts = _attribution_rows(ids), photo_counts(ids)
    for e in treats:
        e.update(treat_fields(e, rows.get(e["event_id"], []), counts.get(e["event_id"], 0)))
        e["has_photo"] = e["photo_count"] >= 1
    return events


def treats_credited_to(dog_id: str, since: Optional[str] = None, until: Optional[str] = None,
                       local_date: Optional[str] = None) -> list[dict]:
    """Treat events of OTHER dogs whose effective_dog_id is dog_id (C5 listing rule, second half)."""
    from app.database import _row_to_event
    with db_connection() as conn:
        cand = [r["event_id"] for r in conn.execute(
            "SELECT DISTINCT event_id FROM treat_attribution WHERE eaten_by_dog_id = ?", (dog_id,))]
    if not cand:
        return []
    rows = _attribution_rows(cand)
    keep = []
    with db_connection() as conn:
        for eid in cand:
            r = conn.execute("SELECT * FROM events WHERE event_id = ? AND type = 'treat'", (eid,)).fetchone()
            if not r or r["dog_id"] == dog_id:
                continue
            ev = _row_to_event(r)
            if since and ev["ts"] < since or until and ev["ts"] > until:
                continue
            if local_date and ev["local_date"] != local_date:
                continue
            if effective_dog_id(ev["dog_id"], chosen_row(rows.get(eid, []))) == dog_id:
                keep.append(ev)
    return keep


def _mark_event_day_dirty(event_id: str) -> None:
    """Recompute the cached roll-ups of that day for every dog on the account (credit can move)."""
    from app.database import mark_summary_dirty
    ev = _event_row(event_id)
    if not ev or not ev.get("dog_id"):
        return
    owner = get_dog_owner(ev["dog_id"])
    for d in (account_dog_ids(owner) if owner else [ev["dog_id"]]):
        mark_summary_dirty(d, ev["local_date"])


def write_attribution(*, event_id: str, user_id: str, outcome: Any, eaten_by_dog_id: Any, confidence: Any,
                      source: str, client_name: Optional[str] = None, client_id: Optional[str] = None,
                      photo_index: Any = None, note: Any = None) -> dict:
    """Validate and append one treat_attribution row. Returns the treat event with the 7 fields.
    Never writes the treat event's own dog_id or id_method."""
    ev = event_for_user(event_id, user_id)
    if not ev:
        raise HTTPException(status_code=404, detail={"code": "event_not_found"})
    if ev["type"] != "treat":
        raise refusal("not_a_treat_event", 422)
    if outcome not in OUTCOMES:
        raise refusal("invalid_outcome", 422, allowed=list(OUTCOMES))
    if outcome == "eaten":
        if not isinstance(eaten_by_dog_id, str) or not eaten_by_dog_id or not get_dog_by_id(eaten_by_dog_id) \
                or not same_account(eaten_by_dog_id, ev["dog_id"]):
            raise HTTPException(status_code=404, detail={"code": "dog_not_found"})
    elif eaten_by_dog_id is not None:
        raise refusal("eaten_by_dog_id_must_be_null", 422)
    if source == "owner":
        conf = 1.0
    else:
        conf = _float_or_none(confidence)
        if conf is None or not 0.0 <= conf <= 1.0:
            raise refusal("invalid_confidence", 422)
    if photo_index is not None:
        pi = _int_or_none(photo_index)
        if pi is None or pi not in (0, 1, 2):
            raise refusal("invalid_photo_index", 422)
        photo_index = pi
    if note is not None:
        if not isinstance(note, str) or len(note) > ATTRIBUTION_NOTE_MAX_CHARS:
            raise refusal("note_too_long", 422, max_chars=ATTRIBUTION_NOTE_MAX_CHARS)
    if source == "assistant":
        if photo_counts([event_id]).get(event_id, 0) < 1:
            raise refusal("no_evidence", 409)
        if _assistant_writes_today(client_id or client_name or "", ev["dog_id"]) >= ATTRIBUTION_MAX_PER_DAY_PER_ASSISTANT:
            raise refusal("rate_limited", 429)
    with db_connection() as conn:
        conn.execute(
            """INSERT INTO treat_attribution (attribution_id, event_id, outcome, eaten_by_dog_id, confidence, source,
                   client_name, client_id, photo_index, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (uuid7(), event_id, outcome, eaten_by_dog_id if outcome == "eaten" else None, conf, source,
             client_name if source == "assistant" else None, client_id if source == "assistant" else None,
             photo_index, note, _now().isoformat()))
        conn.commit()
    _mark_event_day_dirty(event_id)
    logger.info(f"[IDENTITY] attribution {event_id}: {outcome} {eaten_by_dog_id or ''} conf={conf} by {source}"
                f"{':' + client_name if client_name and source == 'assistant' else ''}")
    return public_treat_event(event_id)


def _assistant_writes_today(client_key: str, dog_id: str) -> int:
    from app.services import settings_service
    tz = settings_service.get_timezone(dog_id)
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with db_connection() as conn:
        r = conn.execute("SELECT COUNT(*) AS n FROM treat_attribution WHERE source = 'assistant' "
                         "AND (client_id = ? OR (client_id IS NULL AND client_name = ?)) AND created_at >= ?",
                         (client_key, client_key, start.isoformat())).fetchone()
    return int(r["n"])


def public_treat_event(event_id: str) -> dict:
    ev = dict(_event_row(event_id) or {})
    ev.pop("user_id", None)
    ev.pop("local_date", None)
    annotate_treats([ev])
    return ev


def unreviewed_treats(user_id: str, since: Optional[str], limit: int) -> dict:
    """get_unreviewed_treats: the user's treats of the last 7 days with photo_count >= 1, no attribution
    row of any source, at least 20 s old; newest first."""
    from app.services.event_store import normalize_ts
    dogs = {d: get_dog_by_id(d) for d in account_dog_ids(user_id)}
    if not dogs:
        return {"treats": [], "remaining": 0}
    now = _now()
    lo = (now - timedelta(days=UNREVIEWED_WINDOW_DAYS)).isoformat()
    if since:
        s = normalize_ts(since)
        if s is None:
            raise refusal("bad_timestamp", 422)
        lo = max(lo, s.isoformat())
    hi = (now - timedelta(seconds=UNREVIEWED_MIN_AGE_S)).isoformat()
    ids = list(dogs)
    with db_connection() as conn:
        rows = conn.execute(
            f"""SELECT e.* FROM events e WHERE e.type = 'treat' AND e.dog_id IN ({','.join('?' * len(ids))})
                  AND e.ts >= ? AND e.ts <= ?
                  AND EXISTS (SELECT 1 FROM photo p WHERE p.kind = 'treat_evidence' AND p.event_id = e.event_id)
                  AND NOT EXISTS (SELECT 1 FROM treat_attribution a WHERE a.event_id = e.event_id)
                ORDER BY e.ts DESC""", (*ids, lo, hi)).fetchall()
    from app.database import _row_to_event
    evs = [_row_to_event(r) for r in rows]
    counts = photo_counts([e["event_id"] for e in evs])
    limit = max(1, min(int(limit), 50))
    out = []
    for e in evs[:limit]:
        d = e.get("data") or {}
        out.append({"event_id": e["event_id"], "ts": e["ts"], "intended_for_dog_id": e["dog_id"],
                    "intended_for_name": (dogs.get(e["dog_id"]) or {}).get("name"), "id_method": d.get("id_method"),
                    "reason": d.get("reason"), "source": d.get("source"), "photo_count": counts.get(e["event_id"], 0)})
    return {"treats": out, "remaining": max(0, len(evs) - len(out))}


def evidence_object(ev: dict, with_detections: bool = False) -> dict:
    """C15 row 6 evidence object (connector form adds pan/tilt/detections)."""
    stills = []
    for p in evidence_stills(ev["event_id"]):
        s = {"photo_index": p["photo_index"], "photo_id": p["photo_id"], "url": photo_url(p["photo_id"]),
             "offset_ms": p["offset_ms"], "light_level": p["light_level"], "ir_mode": p["ir_mode"]}
        if with_detections:
            s.update({"pan_deg": p["pan_deg"], "tilt_deg": p["tilt_deg"], "detections": p["detections"]})
        stills.append(s)
    ch = chosen_row(_attribution_rows([ev["event_id"]]).get(ev["event_id"], []))
    return {"event_id": ev["event_id"], "intended_for_dog_id": ev.get("dog_id"), "stills": stills,
            "attribution": None if not ch else {
                "eaten_outcome": ch["outcome"], "eaten_by_dog_id": ch["eaten_by_dog_id"],
                "eaten_confidence": float(ch["confidence"]), "eaten_source": ch["source"],
                "client_name": ch["client_name"], "note": ch["note"] or ""}}


# ---- identity card (L2, C6) ----------------------------------------------------------------------

def _refs(dog_id: str) -> list[dict]:
    with db_connection() as conn:
        rows = conn.execute("SELECT * FROM dog_reference_photo WHERE dog_id = ? ORDER BY created_at, rowid",
                            (dog_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ir_mode"] = None if d["ir_mode"] is None else bool(d["ir_mode"])
        d["owner_confirmed"] = bool(d["owner_confirmed"])
        out.append(d)
    return out


def public_ref(r: dict) -> dict:
    return {"ref_id": r["ref_id"], "photo_id": r["photo_id"], "url": photo_url(r["photo_id"]), "camera": r["camera"],
            "ir_mode": r["ir_mode"], "added_by": r["added_by"], "owner_confirmed": r["owner_confirmed"],
            "created_at": r["created_at"]}


def _marks(dog_id: str) -> dict:
    with db_connection() as conn:
        r = conn.execute("SELECT marks_owner, marks_assistant FROM dog_identity WHERE dog_id = ?", (dog_id,)).fetchone()
    return {"marks_owner": r["marks_owner"] if r else "", "marks_assistant": r["marks_assistant"] if r else ""}


def name_call_recorded(dog_id: str) -> bool:
    """True when the custom sound slot name_call_<dog_id> holds a custom sound (sounds replace flow)."""
    from app.services import settings_service
    try:
        sounds = settings_service.get_value(dog_id, "sounds") or {}
    except Exception:
        return False
    slot = f"{NAME_CALL_SLOT_PREFIX}{dog_id}"
    return any(isinstance(s, dict) and s.get("id") == slot and s.get("builtin") is False
               for s in (sounds.get("sounds") or []))


def identity_object(dog_id: str) -> dict:
    return {"dog_id": dog_id, **_marks(dog_id), "name_call_recorded": name_call_recorded(dog_id),
            "references": [public_ref(r) for r in _refs(dog_id)]}


def set_marks(dog_id: str, field: str, text: Any) -> tuple[str, str]:
    """Write marks_owner (app) or marks_assistant (connector). Returns (previous, new)."""
    assert field in ("marks_owner", "marks_assistant")
    if not isinstance(text, str):
        raise refusal("invalid_text", 422)
    if len(text) > MARKS_MAX_CHARS:
        raise refusal("marks_too_long", 422, max_chars=MARKS_MAX_CHARS)
    prev = _marks(dog_id)[field]
    with db_connection() as conn:
        conn.execute(f"""INSERT INTO dog_identity (dog_id, {field}, updated_at) VALUES (?, ?, ?)
                         ON CONFLICT(dog_id) DO UPDATE SET {field} = excluded.{field}, updated_at = excluded.updated_at""",
                     (dog_id, text, _now().isoformat()))
        conn.commit()
    return prev, text


def _ref_count(dog_id: str) -> int:
    with db_connection() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM dog_reference_photo WHERE dog_id = ?", (dog_id,)).fetchone()["n"])


def _insert_reference(dog_id: str, jpeg: bytes, camera: str, ir_mode: Optional[bool], added_by: str,
                      owner_confirmed: bool, owner_user_id: Optional[str], source_photo_id: Optional[str]) -> dict:
    if _ref_count(dog_id) >= REFERENCE_MAX_PER_DOG:
        raise refusal("reference_limit", 409, max=REFERENCE_MAX_PER_DOG)
    photo_id, ref_id, now = uuid7(), uuid7(), _now().isoformat()
    fname = f"{photo_id}.jpg"
    (photos_dir() / fname).write_bytes(jpeg)
    with db_connection() as conn:
        conn.execute("""INSERT INTO photo (photo_id, kind, owner_user_id, file, ir_mode, source_photo_id, created_at, expires_at)
                        VALUES (?, 'reference', ?, ?, ?, ?, ?, NULL)""",
                     (photo_id, owner_user_id, fname, None if ir_mode is None else int(ir_mode), source_photo_id, now))
        conn.execute("""INSERT INTO dog_reference_photo (ref_id, dog_id, photo_id, camera, ir_mode, added_by,
                            owner_confirmed, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                     (ref_id, dog_id, photo_id, camera, None if ir_mode is None else int(ir_mode), added_by,
                      int(owner_confirmed), now))
        conn.commit()
    return public_ref(next(r for r in _refs(dog_id) if r["ref_id"] == ref_id))


def add_owner_reference(dog_id: str, raw: bytes, owner_user_id: str) -> dict:
    if _ref_count(dog_id) >= REFERENCE_MAX_PER_DOG:
        raise refusal("reference_limit", 409, max=REFERENCE_MAX_PER_DOG)
    return _insert_reference(dog_id, reencode_jpeg(raw), "phone", None, "owner", True, owner_user_id, None)


def photo_owned_by(photo: Optional[dict], user_id: str) -> bool:
    if not photo:
        return False
    owner = photo.get("owner_user_id")
    if owner:
        return owner == user_id or owner in _owners_user_can_see(user_id)
    return False


def _owners_user_can_see(user_id: str) -> set[str]:
    return {get_dog_owner(d) for d in account_dog_ids(user_id)} - {None}


def add_assistant_reference(dog_id: str, photo_id: str, user_id: str, client_name: str) -> dict:
    photo = get_photo(photo_id) if isinstance(photo_id, str) else None
    if not photo_owned_by(photo, user_id) or not same_owner_as_dog(photo, dog_id):
        raise HTTPException(status_code=404, detail={"code": "photo_not_found"})
    if _ref_count(dog_id) >= REFERENCE_MAX_PER_DOG:
        raise refusal("reference_limit", 409, max=REFERENCE_MAX_PER_DOG)
    raw = photo_bytes(photo)
    if raw is None:
        raise refusal("photo_expired", 410)
    return _insert_reference(dog_id, reencode_jpeg(raw), "robot", photo["ir_mode"], f"assistant:{client_name}",
                             False, photo.get("owner_user_id"), photo_id)


def same_owner_as_dog(photo: dict, dog_id: str) -> bool:
    return photo.get("owner_user_id") == get_dog_owner(dog_id)


def confirm_reference(dog_id: str, ref_id: str) -> dict:
    with db_connection() as conn:
        n = conn.execute("UPDATE dog_reference_photo SET owner_confirmed = 1 WHERE ref_id = ? AND dog_id = ?",
                         (ref_id, dog_id)).rowcount
        conn.commit()
    if not n:
        raise HTTPException(status_code=404, detail={"code": "reference_not_found"})
    return public_ref(next(r for r in _refs(dog_id) if r["ref_id"] == ref_id))


def delete_reference(dog_id: str, ref_id: str) -> dict:
    with db_connection() as conn:
        r = conn.execute("SELECT photo_id FROM dog_reference_photo WHERE ref_id = ? AND dog_id = ?",
                         (ref_id, dog_id)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail={"code": "reference_not_found"})
        conn.execute("DELETE FROM dog_reference_photo WHERE ref_id = ?", (ref_id,))
        p = conn.execute("SELECT file FROM photo WHERE photo_id = ? AND kind = 'reference'", (r["photo_id"],)).fetchone()
        conn.execute("DELETE FROM photo WHERE photo_id = ? AND kind = 'reference'", (r["photo_id"],))
        conn.commit()
    if p:
        (photos_dir() / os.path.basename(p["file"])).unlink(missing_ok=True)
    return {"deleted": True}


def reference_images(dog_id: str) -> list[tuple[dict, Optional[bytes]]]:
    """(reference, JPEG served at long edge 768) for the connector."""
    out = []
    for r in _refs(dog_id):
        p = get_photo(r["photo_id"])
        out.append((r, photo_bytes(p, REFERENCE_SERVE_LONG_EDGE_PX) if p else None))
    return out


# ---- override mirror and status (L4, C3, C14) ----------------------------------------------------

_override_mirror: dict[str, tuple[str, dict]] = {}   # device -> (iso time, the 7 fields)


def _null_override() -> dict:
    return {k: None for k in OVERRIDE_FIELDS}


def mirror_from_status(data: dict) -> dict:
    """The 7 fields as the robot last reported them (absent -> null)."""
    out = _null_override()
    for k in OVERRIDE_FIELDS:
        v = data.get(k) if isinstance(data, dict) else None
        if isinstance(v, (str, int, float)) or v is None:
            out[k] = v
    if out["active_dog_source"] not in ACTIVE_DOG_SOURCES:
        out["active_dog_source"] = None
    return out


def remember_override(device_id: str, fields: dict) -> None:
    _override_mirror[device_id] = (_now().isoformat(), {k: fields.get(k) for k in OVERRIDE_FIELDS})


def forget_mirror(device_id: str) -> None:
    _override_mirror.pop(device_id, None)


def override_status(device_id: Optional[str], last_status: Optional[dict]) -> dict:
    """The 7 fields for the app status payload and get_robot_status: whichever is newer of the robot's
    last status report and what the relay saw since (an override reply or a dog_override event)."""
    data = (last_status or {}).get("data") or {}
    fields = mirror_from_status(data)
    if device_id and device_id in _override_mirror:
        at, m = _override_mirror[device_id]
        if at > str((last_status or {}).get("ts") or ""):
            fields = dict(m)
    return fields


def robot_identity_enabled(last_status: Optional[dict]) -> bool:
    return enabled() and ((last_status or {}).get("data") or {}).get("dog_identity_enabled") is True


def on_dog_override_event(device_id: str, ev: dict) -> None:
    """A dog_override event (set / cleared / expired) updates the mirror at once."""
    from app.services import robot_state
    d = ev.get("data") or {}
    action = d.get("action")
    if action == "set":
        remember_override(device_id, {
            "override_id": d.get("override_id"), "override_dog_id": ev.get("dog_id"),
            "override_expires_at": d.get("expires_at"), "override_set_by": d.get("set_by"),
            "override_reason": d.get("reason"), "active_dog_id": ev.get("dog_id"), "active_dog_source": "override"})
    elif action in ("cleared", "expired"):
        st = robot_state.get(device_id)
        active, src = (st.get("session_dog_id"), "session") if st.get("session_dog_id") else \
            ((st.get("selected_dog_id"), "owner_selected") if st.get("selected_dog_id") else (None, "none"))
        remember_override(device_id, {**_null_override(), "active_dog_id": active, "active_dog_source": src})


# ---- per-robot rate limits for the new commands (relay side) -------------------------------------

_last_scan: dict[str, float] = {}
_name_calls: dict[str, list[float]] = {}


def check_scan_rate(device_id: str) -> None:
    now = time.monotonic()
    if now - _last_scan.get(device_id, -1e9) < SCAN_MIN_INTERVAL_S:
        raise refusal("rate_limited", 429, retry_after_s=int(SCAN_MIN_INTERVAL_S - (now - _last_scan[device_id])) + 1)
    _last_scan[device_id] = now


def check_name_call_rate(device_id: str) -> None:
    now = time.monotonic()
    recent = [t for t in _name_calls.get(device_id, []) if now - t < 60.0]
    if len(recent) >= NAME_CALL_MAX_PER_MIN:
        raise refusal("rate_limited", 429, retry_after_s=int(60 - (now - recent[0])) + 1)
    recent.append(now)
    _name_calls[device_id] = recent


def scan_crop_photo_ids(scan_id: str) -> dict[int, str]:
    with db_connection() as conn:
        rows = conn.execute("SELECT photo_index, photo_id FROM photo WHERE kind = 'scan_crop' AND group_id = ?",
                            (scan_id,)).fetchall()
    return {int(r["photo_index"]): r["photo_id"] for r in rows}


def client_name_for(actor_label: str) -> str:
    """'connector:<client_id>' -> the assistant's registered client name (e.g. Claude)."""
    if actor_label.startswith("connector:"):
        try:
            from app.mcp_server import oauth_db
            c = oauth_db.load_client(actor_label.split(":", 1)[1])
            name = (c or {}).get("_client_name") or (c or {}).get("client_name")
            if name:
                return str(name)[:64]
        except Exception:
            pass
        return "assistant"
    return actor_label
