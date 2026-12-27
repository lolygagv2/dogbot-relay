"""Frame Feed storage: tables, intake of frame_sample uploads (L1), label rows, the 20 GB cap.

Images live in data/photos/frame_feed/<sample_id>.jpg, not in data/media: everything in data/media is
deleted 24 h after it was written (media_files.cleanup_old_files), whatever the photo row says."""
from __future__ import annotations

import base64
import io
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from app.config import get_settings
from app.database import db_connection
from app.services import media_files
from app.services.dog_identity import _float_or_none, _int_or_none, iso_ms, photos_dir, uuid7
from frame_feed import contract as c

logger = logging.getLogger("frame_feed")
MAX_IMAGE_BYTES = 5 * 1024 * 1024
CAP_CHUNK = 1000
_unmapped_logged: set[str] = set()

_TABLES = """
CREATE TABLE IF NOT EXISTS frame_sample (
    sample_id TEXT PRIMARY KEY, owner_user_id TEXT, device_id TEXT, photo_id TEXT NOT NULL,
    captured_at TEXT NOT NULL, reason TEXT NOT NULL, burst_id TEXT, burst_seq INTEGER, tag_text TEXT,
    mode TEXT, cue TEXT, box TEXT, frame_w INTEGER, frame_h INTEGER, light_level INTEGER, ir_mode INTEGER,
    pan_deg REAL, tilt_deg REAL, camera_id TEXT, local_label TEXT, local_conf REAL, dog_id TEXT,
    detector_model TEXT, pose_model TEXT, received_at TEXT NOT NULL,
    label_state TEXT NOT NULL DEFAULT 'pending', label_attempts INTEGER NOT NULL DEFAULT 0,
    in_ruler INTEGER NOT NULL DEFAULT 0, image_bytes INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_frame_sample_state ON frame_sample(label_state, received_at);
CREATE INDEX IF NOT EXISTS idx_frame_sample_burst ON frame_sample(burst_id);
CREATE INDEX IF NOT EXISTS idx_frame_sample_owner ON frame_sample(owner_user_id, received_at);
CREATE INDEX IF NOT EXISTS idx_frame_sample_ruler ON frame_sample(in_ruler);
CREATE TABLE IF NOT EXISTS frame_label (
    label_id TEXT PRIMARY KEY, sample_id TEXT NOT NULL, source TEXT NOT NULL, model TEXT, prompt_version TEXT,
    label_set_version TEXT NOT NULL, dog_visible INTEGER NOT NULL, dog_count INTEGER NOT NULL,
    posture TEXT NOT NULL, signals TEXT NOT NULL, owner_word TEXT NOT NULL, confidence REAL,
    seen_dog_id TEXT, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_frame_label_sample ON frame_label(sample_id, source, model);
CREATE TABLE IF NOT EXISTS burst_label (
    burst_label_id TEXT PRIMARY KEY, burst_id TEXT NOT NULL, source TEXT NOT NULL, model TEXT,
    prompt_version TEXT, action TEXT NOT NULL, owner_word TEXT, signals TEXT NOT NULL, confidence REAL,
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_burst_label_burst ON burst_label(burst_id);
CREATE TABLE IF NOT EXISTS frame_label_run (
    run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, model TEXT NOT NULL,
    n_requests INTEGER NOT NULL DEFAULT 0, n_ok INTEGER NOT NULL DEFAULT 0, n_failed INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    batch_ids TEXT NOT NULL DEFAULT '[]');
"""


def enabled() -> bool:
    return bool(get_settings().frame_feed_enabled)


def label_model() -> str:
    return get_settings().frame_label_model


def now_iso() -> str:
    return iso_ms(datetime.now(timezone.utc))


def init_tables() -> None:
    """Additive only: new tables and one new column, nothing existing is touched."""
    with db_connection() as conn:
        conn.executescript(_TABLES)
        if "label_source" not in {r["name"] for r in conn.execute("PRAGMA table_info(frame_sample)")}:
            try:
                conn.execute("ALTER TABLE frame_sample ADD COLUMN label_source TEXT")
            except sqlite3.OperationalError as e:   # another process added it a moment ago
                if "duplicate column" not in str(e):
                    raise
        conn.commit()


def image_path(sample_id: str) -> Path:
    d = photos_dir() / "frame_feed"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{sample_id}.jpg"


def _uuid(v: Any) -> Optional[str]:
    try:
        return str(uuid.UUID(v)) if isinstance(v, str) else None
    except ValueError:
        return None


def _text(v: Any, limit: int = 64) -> Optional[str]:
    return v.strip()[:limit] or None if isinstance(v, str) else None


def _tri(v: Any) -> Optional[int]:
    return int(v) if isinstance(v, bool) else None


# ---------------------------------------------------------------- intake (L1)


def _uploaded_file(device_id: str, msg: dict) -> Optional[Path]:
    """The still this robot uploaded first (POST /api/media/upload), only if it is this robot's own."""
    name = media_files.filename_from_url(msg.get("image_url"))
    return media_files.resolve(name) if name and name.startswith(f"{device_id}_") else None


def handle_upload(device_id: str, owner: Optional[str], msg: dict) -> dict:
    """One photo_upload with kind frame_sample -> {ok, photo_id, duplicate} or {ok: False, error}.
    The robot's temporary upload in data/media is always removed: the sample keeps its own copy."""
    upload = _uploaded_file(device_id, msg)
    try:
        if not enabled():
            return {"ok": True, "photo_id": None, "duplicate": False}   # acknowledged and discarded
        return _intake(device_id, owner, msg, upload)
    finally:
        if upload:
            upload.unlink(missing_ok=True)


def _intake(device_id: str, owner: Optional[str], msg: dict, upload: Optional[Path]) -> dict:
    def bad(error: str) -> dict:
        return {"ok": False, "error": error}

    sample_id = _uuid(msg.get("sample_id"))
    if not sample_id:
        return bad("bad_sample_id")
    with db_connection() as conn:
        dup = conn.execute("SELECT photo_id FROM frame_sample WHERE sample_id = ?", (sample_id,)).fetchone()
    if dup:
        return {"ok": True, "photo_id": dup["photo_id"], "duplicate": True}
    if msg.get("reason") not in c.REASONS or msg["reason"] == "import":
        return bad("bad_reason")
    try:
        captured = datetime.fromisoformat(str(msg.get("captured_at")).replace("Z", "+00:00"))
        if captured.tzinfo is None:
            raise ValueError
    except ValueError:
        return bad("bad_captured_at")
    burst_id, burst_seq = None, None
    if msg.get("burst_id") is not None:
        burst_id, burst_seq = _uuid(msg["burst_id"]), _int_or_none(msg.get("burst_seq"))
        if not burst_id or burst_seq is None or burst_seq < 0:
            return bad("bad_burst")
    raw = upload.read_bytes() if upload else None
    if raw is None and isinstance(msg.get("image"), str):
        try:
            raw = base64.b64decode(msg["image"])
        except ValueError:
            return bad("bad_image")
    if raw is None:
        return bad("image_not_found")
    if not is_jpeg(raw):
        return bad("bad_image")
    box = msg.get("box") if isinstance(msg.get("box"), dict) else {}
    box = {k: _float_or_none(box.get(k)) for k in ("x", "y", "w", "h", "conf")}
    row = {
        "sample_id": sample_id, "owner_user_id": owner, "device_id": device_id, "captured_at": iso_ms(captured),
        "reason": msg["reason"], "burst_id": burst_id, "burst_seq": burst_seq,
        "tag_text": _text(msg.get("tag_text"), c.FF_TAG_TEXT_MAX_CHARS), "mode": _text(msg.get("mode")),
        "cue": _text(msg.get("cue")), "box": None if None in box.values() else json.dumps(box),
        "frame_w": _int_or_none(msg.get("frame_w")), "frame_h": _int_or_none(msg.get("frame_h")),
        "light_level": _int_or_none(msg.get("light_level")), "ir_mode": _tri(msg.get("ir_mode")),
        "pan_deg": _float_or_none(msg.get("pan_deg")), "tilt_deg": _float_or_none(msg.get("tilt_deg")),
        "camera_id": _text(msg.get("camera_id")), "local_label": _text(msg.get("local_label")),
        "local_conf": _float_or_none(msg.get("local_conf")),
        "label_source": msg.get("label_source") if msg.get("label_source") in c.LABEL_SOURCES else None, "dog_id": _text(msg.get("dog_id")),
        "detector_model": _text(msg.get("detector_model"), 128), "pose_model": _text(msg.get("pose_model"), 128)}
    photo_id = add_sample(row, raw)
    if photo_id is None:   # a concurrent repeat
        return {"ok": True, "photo_id": None, "duplicate": True}
    return {"ok": True, "photo_id": photo_id, "duplicate": False}


def is_jpeg(raw: bytes) -> bool:
    from PIL import Image
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
            return img.format == "JPEG"
    except Exception:
        return False


def add_sample(row: dict, jpeg: bytes) -> Optional[str]:
    """Image + photo row + frame_sample row + the robot's own label. None if the sample already exists."""
    sample_id, photo_id, now = row["sample_id"], uuid7(), now_iso()
    path = image_path(sample_id)
    with db_connection() as conn:
        try:
            conn.execute("""INSERT INTO photo (photo_id, kind, owner_user_id, device_id, group_id, photo_index, file,
                                light_level, ir_mode, pan_deg, tilt_deg, created_at, expires_at)
                            VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, NULL)""",
                         (photo_id, c.KIND, row["owner_user_id"], row.get("device_id"), sample_id,
                          f"frame_feed/{sample_id}.jpg", row.get("light_level"), row.get("ir_mode"),
                          row.get("pan_deg"), row.get("tilt_deg"), now))
            full = {**row, "photo_id": photo_id, "received_at": now, "image_bytes": len(jpeg)}
            conn.execute(f"INSERT INTO frame_sample ({', '.join(full)}) VALUES ({', '.join('?' * len(full))})",
                         list(full.values()))
        except sqlite3.IntegrityError:
            conn.rollback()
            return None
        if row.get("local_label"):
            insert_frame_label(conn, sample_id, "robot", posture=local_posture(row["local_label"]),
                               confidence=row.get("local_conf"))
        path.write_bytes(jpeg)   # before the commit: a row never points at a missing image
        conn.commit()
    return photo_id


def local_posture(label: str) -> str:
    posture = c.LOCAL_TO_POSTURE.get(label)
    if posture is None and label not in _unmapped_logged:
        _unmapped_logged.add(label)
        logger.warning(f"[FRAME-FEED] local_label {label!r} is not in LOCAL_TO_POSTURE; stored as other")
    return posture or "other"


# ---------------------------------------------------------------- label rows (append-only)


def insert_frame_label(conn, sample_id: str, source: str, *, posture: str, confidence: Optional[float],
                       model: Optional[str] = None, dog_visible: bool = True, dog_count: int = 1,
                       signals: Iterable[str] = (), owner_word: str = "none", seen_dog_id: Optional[str] = None,
                       note: str = "") -> str:
    label_id = uuid7()
    conn.execute("""INSERT INTO frame_label (label_id, sample_id, source, model, prompt_version, label_set_version,
                        dog_visible, dog_count, posture, signals, owner_word, confidence, seen_dog_id, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                 (label_id, sample_id, source, model, c.PROMPT_VERSION if source == "claude" else None,
                  c.LABEL_SET_VERSION, int(dog_visible), dog_count, posture, json.dumps(list(signals)), owner_word,
                  confidence, seen_dog_id, note[:c.NOTE_MAX_CHARS], now_iso()))
    return label_id


def insert_burst_label(conn, burst_id: str, source: str, *, action: str, model: Optional[str] = None,
                       owner_word: Optional[str] = None, signals: Iterable[str] = (), confidence: float = 1.0,
                       note: str = "") -> None:
    conn.execute("""INSERT INTO burst_label (burst_label_id, burst_id, source, model, prompt_version, action,
                        owner_word, signals, confidence, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                 (uuid7(), burst_id, source, model, c.PROMPT_VERSION if source == "claude" else None,
                  action[:c.ACTION_MAX_CHARS], owner_word, json.dumps(list(signals)), confidence,
                  note[:c.NOTE_MAX_CHARS], now_iso()))


def latest_label(conn, sample_id: str, source: str, model: Optional[str] = None) -> Optional[dict]:
    """The newest row of one source (and model). rowid breaks ties within a millisecond."""
    r = conn.execute("SELECT * FROM frame_label WHERE sample_id = ? AND source = ? AND (? IS NULL OR model = ?) "
                     "ORDER BY created_at DESC, rowid DESC LIMIT 1", (sample_id, source, model, model)).fetchone()
    return label_dict(r) if r else None


def chosen_label(conn, sample_id: str) -> Optional[dict]:
    """F7: the newest owner row, else the newest claude row of the current FRAME_LABEL_MODEL."""
    return latest_label(conn, sample_id, "owner") or latest_label(conn, sample_id, "claude", label_model())


def label_dict(r) -> dict:
    d = dict(r)
    d["signals"] = json.loads(d["signals"])
    d["dog_visible"] = bool(d["dog_visible"])
    return d


def sample_dict(r) -> dict:
    d = dict(r)
    d["box"] = json.loads(d["box"]) if d["box"] else None
    d["ir_mode"] = None if d["ir_mode"] is None else bool(d["ir_mode"])
    d["in_ruler"] = bool(d["in_ruler"])
    return d


# ---------------------------------------------------------------- storage cap


def enforce_cap(max_bytes: int = c.FF_RELAY_MAX_GB * 1024 ** 3) -> int:
    """Over the cap: delete the oldest samples outside the ruler and without an owner label, 1000 at a
    time. Their label rows stay (append-only tables). Returns how many were deleted."""
    total = 0
    while True:
        with db_connection() as conn:
            used = conn.execute("SELECT COALESCE(SUM(image_bytes), 0) FROM frame_sample").fetchone()[0]
            if used <= max_bytes:
                break
            ids = [r[0] for r in conn.execute(
                """SELECT sample_id FROM frame_sample s WHERE in_ruler = 0 AND NOT EXISTS
                       (SELECT 1 FROM frame_label l WHERE l.sample_id = s.sample_id AND l.source = 'owner')
                   ORDER BY received_at, rowid LIMIT ?""", (CAP_CHUNK,))]
            if not ids:
                logger.warning(f"[FRAME-FEED] {used} bytes stored, over the cap, but every sample left is protected")
                break
            conn.executemany("DELETE FROM photo WHERE kind = 'frame_sample' AND group_id = ?", [(i,) for i in ids])
            conn.executemany("DELETE FROM frame_sample WHERE sample_id = ?", [(i,) for i in ids])
            conn.commit()
        for i in ids:
            image_path(i).unlink(missing_ok=True)
        total += len(ids)
        logger.info(f"[FRAME-FEED] storage cap: {used} bytes stored, deleted the {len(ids)} oldest samples")
    return total
