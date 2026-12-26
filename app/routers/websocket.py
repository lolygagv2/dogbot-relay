import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect

from app.auth import decode_token, verify_device_signature, verify_device_signature_with_timestamp
from app.config import Settings, get_settings
from app.connection_manager import ConnectionManager, get_connection_manager
from app.event_buffer import is_durable_event, replay_manager
from app.database import (
    get_device_owner as db_get_device_owner,
    get_dog_owner,
    get_device_secret as db_get_device_secret,
    get_metrics as db_get_metrics,
    get_user_dogs,
    get_network_state as db_get_network_state,
    insert_activity_event as db_insert_activity_event,
    log_metric as db_log_metric,
    log_mission as db_log_mission,
    mark_robot_event_processed as db_mark_robot_event_processed,
    save_network_state as db_save_network_state,
    store_event as db_store_event,
)
from app.routers.device import get_device_data, update_device_online_status
from app.services import event_store as typed_event_store, push_service, settings_service, sleep_wake
from app.services.treat_watchdog import get_treat_watchdog
from app.services.turn_service import turn_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["WebSocket"])

# Track active WebRTC sessions
# session_id -> {"app_ws": WebSocket, "device_id": str, "user_id": str}
webrtc_sessions: dict[str, dict] = {}

# Stale command threshold in milliseconds
STALE_COMMAND_THRESHOLD_MS = 2000

# B2 — Session handshake / heartbeat parameters
SESSION_HELLO_TIMEOUT_SECONDS = 5
SESSION_HEARTBEAT_TIMEOUT_SECONDS = 25
SESSION_HEARTBEAT_CHECK_INTERVAL = 5

# WS close codes (B2)
WS_CLOSE_HELLO_FAILED = 4000          # missing/invalid session_hello or user_id mismatch
WS_CLOSE_AUTH_FAILED = 4001           # invalid/expired JWT or device signature — permanent, re-auth
WS_CLOSE_HEARTBEAT_TIMEOUT = 4002     # no ping for SESSION_HEARTBEAT_TIMEOUT_SECONDS
WS_CLOSE_SESSION_SUPERSEDED = 4003    # replaced by a newer session — expected, app should not retry

# Signaling frame types subject to session_id validation (B2.4)
SIGNALING_TYPES = {"webrtc_request", "webrtc_offer", "webrtc_answer", "webrtc_ice", "webrtc_close"}

# High-frequency drive commands — minimal logging, skip rate limiting
DRIVE_COMMANDS = {"motor", "servo", "pan_tilt"}

# Large message rejection threshold (1MB) - Build 38
# Messages over this size should use HTTP upload instead
MAX_WEBSOCKET_MESSAGE_SIZE = 1 * 1024 * 1024

# Large message threshold for logging warnings (5MB)
LARGE_MESSAGE_THRESHOLD = 5 * 1024 * 1024

# Event types that should be logged for verification (P2: Build 34)
# Extended in Build 34 Task 2 & 3 to include upload and mission completion events
TRACKED_EVENTS = {
    # Mission events
    "mission_progress",
    "mission_complete",
    "mission_stopped",
    # Detection events
    "dog_detected",
    "treat_dispensed",
    # Upload events (Robot -> App)
    "upload_complete",
    "upload_error",
    "upload_result",
    # Audio state
    "audio_state",
    # Silent Guardian / panic (contract 2026-08-31)
    "sg_summary",
    "panic_alert",
    # Schedule events (Robot -> App) - Build 38
    "schedule_created",
    "schedule_updated",
    "schedule_deleted",
    "schedule_triggered",
}

# Map legacy robot event names → activity_events.type for auto-persist
LEGACY_TO_ACTIVITY_TYPE = {
    "bark": "bark",
    "bark_detected": "bark",  # alias kept for backwards compat
    "dog_detected": "behavior_flag",
    "treat_dispensed": "treat_dispensed",
    "alert": "guardian_alert",
    "unknown_dog_detected": "guardian_alert",
    "guardian": "guardian",
    # Silent Guardian summaries and panic alerts (robot contract 2026-08-31,
    # commit 137a5e8) land in the same activity type as guardian events. The
    # originating event name is preserved in the payload's "event" key so the
    # app and the push mapper can still tell them apart.
    "sg_summary": "guardian",
    "panic_alert": "guardian",
    "mission_complete": "mission_completed",
    "mission_progress": "mission_progress",
    "mission_stopped": "mission_stopped",
    # Smart plug (Adaptil diffuser) on/off changes (robot 248f9e5, 2026-11-11). Own activity
    # type, so no push: plug changes are informational, and plug_unreachable is never an alert.
    "smart_plug": "smart_plug",
    # Ultrasonic tweeter plays (2026-11-13; robot to emit, same shape as smart_plug). Own activity
    # type, no push.
    "ultrasonic": "ultrasonic",
}

# Robot events routed to the "guardian" activity type. Their meaningful fields
# sit at the message top level rather than nested under "data", so everything
# outside the envelope below is merged into the stored payload.
_GUARDIAN_LIKE_EVENTS = {"guardian", "sg_summary", "panic_alert"}
# Other events whose fields may sit at the top level: flattened the same way.
# "alert" (2026-11-19): keep any top-level reason / alert_type the robot sends, and tag the row
# event="alert" so the push mapper can tell a bare robot alert from unknown_dog_detected.
_FLATTENED_EVENTS = _GUARDIAN_LIKE_EVENTS | {"smart_plug", "ultrasonic", "alert"}
# Robot events that may arrive as {"type": X} without an "event" key; they are given
# "event": X so they take the legacy event path (store, activity history, forward).
_TYPE_AS_EVENT = {"smart_plug", "ultrasonic"}


def _normalize_robot_event(message: dict) -> None:
    t = message.get("type")
    if t in _TYPE_AS_EVENT and "event" not in message:
        message["event"] = t


# ROBOT-STATE v2 (E3): the legacy mode frame is retired. If an old robot still sends one it is
# dropped on arrival: never stored, buffered or forwarded. robot_state frames replace it.
_RETIRED_ROBOT_FRAMES = frozenset({"mode_" + "changed"})


def _is_retired_frame(message: dict) -> bool:
    return message.get("event") in _RETIRED_ROBOT_FRAMES or message.get("type") in _RETIRED_ROBOT_FRAMES


def _status_fields(message: dict) -> dict:
    """mode / asleep / session_dog_id from a status_update, top level or inside data."""
    data = message.get("data") if isinstance(message.get("data"), dict) else {}
    out = dict(data)
    for k in ("mode", "asleep", "session_dog_id", "selected_dog_id", "selected_dog_changed_locally"):
        if k in message:
            out[k] = message[k]
    return out


def _identity_on() -> bool:
    from app.services import dog_identity
    return dog_identity.enabled()


async def _handle_photo_upload(device_id: str, message: dict, websocket) -> None:
    """photo_upload (Dog Identity v1): store / de-duplicate / link one still, then ack on the same socket."""
    from app.services import dog_identity
    manager = get_connection_manager()
    try:
        res = await asyncio.get_running_loop().run_in_executor(
            None, dog_identity.store_photo_upload, device_id, manager.get_device_owner(device_id), message)
    except Exception as e:  # never break the robot loop over a still
        logger.error(f"[IDENTITY] photo_upload from {device_id} failed: {e}")
        res = {"ok": False, "error": "internal_error"}
    if not res.get("ok"):
        logger.warning(f"[IDENTITY] photo_upload from {device_id} rejected: {res.get('error')} "
                       f"kind={message.get('kind')} index={message.get('index')}")
    ack = {"type": "photo_upload_ack", "kind": message.get("kind"), "index": message.get("index"),
           "ok": bool(res.get("ok")), "photo_id": res.get("photo_id"), "duplicate": bool(res.get("duplicate"))}
    ack["scan_id" if message.get("kind") == "scan_crop" else "evidence_id"] = \
        message.get("scan_id") if message.get("kind") == "scan_crop" else message.get("evidence_id")
    if res.get("error"):
        ack["error"] = res["error"]
    try:
        await websocket.send_json(ack)
    except Exception as e:  # pragma: no cover
        logger.debug(f"[IDENTITY] ack to {device_id} not sent: {e}")


async def _handle_robot_command_result(device_id: str, message: dict) -> None:
    """A robot command_result (or photo_ready, turned into one): resolve waiters, apply it to the
    robot state (C1 / C2 / C3) and forward it to the owner's apps."""
    from app.services import command_results, photo_gallery, robot_state
    manager = get_connection_manager()
    if message.get("type") == "photo_ready":
        # Deferred take_photo (capture > 8 s): the final result for that command_id.
        message = command_results.from_photo_ready(message)
    cid = str(message.get("command_id") or "")
    if not cid:
        logger.warning(f"[CMD-RESULT] {device_id}: missing command_id")
        return
    meta = command_results.resolve(cid, message) or {}
    if not command_results.is_interim(message):
        robot_state.on_command_result(device_id, meta, message)
    command = meta.get("command") or message.get("command")
    logger.info(f"[CMD-RESULT] {device_id}: {command or '?'} {cid} success={message.get('success')}")
    gallery_id = photo_gallery.record_take_photo(cid, meta, message)
    owner_id = manager.get_device_owner(device_id)
    if owner_id:
        await manager.send_to_user_apps(owner_id, {
            "type": "command_result",
            "command_id": cid,
            "command": command,
            "gallery_photo_id": gallery_id,
            "dog_id": meta.get("dog_id") or message.get("dog_id"),
            "device_id": device_id,
            "success": message.get("success") is True,
            "result": message.get("result"),
            "error": message.get("error"),
            "duration_ms": message.get("duration_ms"),
            "timestamp": message.get("timestamp") or datetime.now(timezone.utc).isoformat(),
        })


async def _app_command_preflight(websocket: WebSocket, user_id: str, target_device: str,
                                 message: dict) -> tuple[bool, Optional[Any], Optional[Any]]:
    """ROBOT-STATE v2 for one app command frame. Returns (handled, on_sent, on_fail).

    handled=True: the relay already answered (select_dog stored; or a command_result with
    success false: robot_offline, invalid_mode, ...) and nothing goes to the robot. Otherwise
    set_mode / set_sleep have been rewritten into C1 / C3, and on_sent / on_fail report
    robot_timeout (2000 ms) or a failed wake back to this app socket. Nothing is queued."""
    from app.services import robot_state
    manager = get_connection_manager()
    command = message.get("command")
    if manager.get_device_owner(target_device) != user_id:
        return False, None, None   # the forwarder refuses it (not authorized)
    send = websocket.send_json
    if command == "select_dog":
        data = message.get("data") if isinstance(message.get("data"), dict) else {}
        dog_id = data.get("dog_id") or None
        if dog_id is not None and get_dog_owner(dog_id) != user_id:
            await _safe_send_json(websocket, robot_state.command_result_frame(
                target_device, command, message.get("command_id"), "unknown_dog"))
        else:
            await robot_state.select_dog(target_device, dog_id, "app")   # E2 frames follow
        return True, None, None
    if not manager.is_robot_online(target_device):
        await _safe_send_json(websocket, robot_state.command_result_frame(
            target_device, command, message.get("command_id"), robot_state.ERR_OFFLINE))
        return True, None, None
    async def on_fail(error: str) -> None:   # a failed wake-first: the command was never sent
        await _safe_send_json(websocket, robot_state.command_result_frame(
            target_device, command, message.get("command_id"), error))

    if command not in ("set_mode", "set_sleep"):
        robot_state.stamp_app_frame(message)   # data.source = "app"; the caller's source -> data.reason
        return False, None, on_fail
    err = robot_state.prepare_app_state_command(user_id, target_device, message)
    if err:
        await _safe_send_json(websocket, robot_state.command_result_frame(
            target_device, command, message.get("command_id"), err))
        return True, None, None
    cid = message["command_id"]

    async def on_sent() -> None:
        asyncio.get_running_loop().create_task(
            robot_state.watch_app_command(target_device, command, cid, send))
    return False, on_sent, on_fail

# Message-envelope keys — routing/transport metadata that must never be copied
# into an activity payload when flattening a top-level robot event.
_ENVELOPE_KEYS = frozenset({
    "type", "data", "payload", "device_id", "timestamp", "id", "event_id",
    "seq", "ts_server", "dog_id",
})

# Dog-identity display/provenance fields the app reads back from the activity
# payload (dog-id contract 2026-07-12).
_DOG_PAYLOAD_KEYS = ("dog_name", "id_method")


def _resolve_dog_fields(message: dict, sub: dict) -> tuple[Optional[str], dict]:
    """Resolve the row-level dog_id and fold dog_name/id_method into the payload.

    Robots place dog identity either at the message top level or nested inside the
    event's data/payload sub-dict. The app's REST timeline hydration keys off the
    ``activity_events.dog_id`` COLUMN, so we lift the id out to the row level here
    instead of leaving it buried in the payload. ``dog_name`` and ``id_method`` are
    display/provenance fields the app reads back from the payload, so we make sure
    they land there regardless of where the robot put them.

    Returns ``(dog_id_or_None, enriched_payload)``. The returned payload is a copy;
    the caller's sub-dict is not mutated.
    """
    dog_id = message.get("dog_id") or sub.get("dog_id")
    if not dog_id:  # normalize "" / missing → None so the column stays clean
        dog_id = None
    enriched = dict(sub)
    for key in _DOG_PAYLOAD_KEYS:
        if enriched.get(key) is None and message.get(key) is not None:
            enriched[key] = message[key]
    return dog_id, enriched


def get_client_ip(websocket: WebSocket) -> str:
    """Extract client IP from WebSocket, checking X-Forwarded-For for proxied connections."""
    forwarded_for = websocket.headers.get("x-forwarded-for")
    if forwarded_for:
        # X-Forwarded-For can be comma-separated; first entry is the real client
        return forwarded_for.split(",")[0].strip()
    if websocket.client:
        return websocket.client.host
    return "unknown"


def is_stale_command(message: dict) -> tuple[bool, int]:
    """
    Check if a command is stale based on its timestamp.
    Returns (is_stale, age_ms).
    Commands without timestamps are not considered stale.
    """
    ts = message.get("timestamp")
    if ts is None:
        return False, 0

    now_ms = int(time.time() * 1000)
    age_ms = now_ms - ts

    return age_ms > STALE_COMMAND_THRESHOLD_MS, age_ms


def maybe_store_event(device_id: str, owner_id: str, message: dict):
    """Store a robot event if it's a storable type. Fire-and-forget."""
    event_type = message.get("event") or message.get("type")
    if not event_type or not owner_id:
        return
    try:
        db_store_event(device_id, owner_id, event_type, message)
    except Exception as e:
        logger.error(f"[EVENT-STORE] Failed to store {event_type} for {device_id}: {e}")


def _is_replayed_duplicate(message: dict) -> bool:
    """True if this message's event id was already applied to non-idempotent
    sinks (metric increments / mission log). First sighting records the id and
    returns False. Messages without any id are never treated as duplicates."""
    event_id = message.get("event_id") or message.get("id")
    if not event_id:
        return False
    try:
        return not db_mark_robot_event_processed(str(event_id))
    except Exception as e:
        logger.error(f"[DEDUP] processed-event ledger check failed: {e}")
        return False


def _maybe_persist_as_activity(device_id: str, owner_id: str, message: dict):
    """Auto-persist mapped legacy robot events to activity_events table.

    Fire-and-forget: errors are logged but never break WS forwarding.
    """
    event_name = message.get("event") or message.get("type")
    if not event_name or not owner_id:
        return
    activity_type = LEGACY_TO_ACTIVITY_TYPE.get(event_name)
    if not activity_type:
        return

    # Live query responses (sg_summary action="status_pull") are forwarded to the
    # app but never written to history, where they would be pure noise.
    if not is_durable_event(event_name, message):
        return

    if event_name == "alert":   # 2026-11-19: see what the robot actually sends (empty-payload alerts)
        logger.info(f"[ALERT-RAW] {device_id}: {json.dumps(message, default=str)[:1000]}")

    try:
        event_id = message.get("event_id") or message.get("id") or str(uuid.uuid4())
        data = message.get("data") or {}
        timestamp = message.get("timestamp") or datetime.now(timezone.utc).isoformat()

        # Guardian-family events (guardian / sg_summary / panic_alert) carry
        # their meaningful fields at the message top level, not nested under
        # "data" — action, escalation_level, session_id, severity, and, since
        # robot 137a5e8, bark_types/headline/aggressive_tag/panic_episodes on
        # action="stopped". Merge everything outside the transport envelope
        # rather than an allowlist: an allowlist silently drops any field the
        # robot adds later, which is exactly how the 137a5e8 fields would have
        # been lost. "event" is deliberately merged too — it is what tells the
        # app and the push mapper which of the three folded event types this row
        # came from.
        if event_name in _FLATTENED_EVENTS:
            extra = {k: v for k, v in message.items() if k not in _ENVELOPE_KEYS}
            data = {**data, **extra}
            data.setdefault("event", event_name)

        # Lift dog_id to the row-level column and keep dog_name/id_method in payload.
        dog_id, data = _resolve_dog_fields(message, data)

        stored = db_insert_activity_event(
            event_id=event_id,
            user_id=owner_id,
            device_id=device_id,
            dog_id=dog_id,
            type=activity_type,
            timestamp=timestamp,
            payload=data,
        )
        logger.info(f"[ACTIVITY-AUTO] Persisted {event_name}->{activity_type} id={event_id} device={device_id}")

        # Plug / tweeter changes also go to the typed events table, so get_events and the day
        # summary (and so the assistants) can see them (2026-11-13).
        if event_name in typed_event_store.WS_TYPED_EVENTS:
            typed_event_store.record_ws_device_event(
                device_id, owner_id, event_name, event_id, timestamp, data)

        # FCM push (contract 2026-07-30) — only on first insert, so buffered
        # replays of the same event never re-notify.
        if stored["inserted"]:
            asyncio.create_task(push_service.notify_activity_event(
                user_id=owner_id,
                row_type=activity_type,
                dog_id=dog_id,
                payload=data,
                event_id=event_id,
            ))
    except Exception as e:
        logger.error(f"[ACTIVITY-AUTO] Failed to persist {event_name} for {device_id}: {e}")


def maybe_buffer_event(device_id: str, message: dict) -> Optional[int]:
    """Buffer a device event for offline replay.

    Stamps seq, ts_server, and event_id in-place on all sequenced events so that
    live forwarding and replay share a single stable id for app-side dedup against
    /api/activity rows.
    """
    event_type = message.get("event") or message.get("type")
    if not event_type:
        return None
    buf = replay_manager.get_or_create(device_id)
    seq = buf.append(event_type, message)
    if seq is not None:
        message["seq"] = seq
        # Stamp this event's own server timestamp (the buffer records it per
        # sequenced event, whether ring-buffered, latched, or neither).
        message["ts_server"] = buf.last_ts_server
        # Assign a stable event_id once — used by both DB storage and WS forwarding/replay.
        # Prefer the robot's own unique id (sent as "id" on replayed events) so a
        # replay carries the SAME event_id as the original delivery and dedupes
        # at every persistence sink; mint a uuid only when the robot sent none.
        if "event_id" not in message:
            robot_id = message.get("id")
            message["event_id"] = str(robot_id) if robot_id else str(uuid.uuid4())
    return seq


def _maybe_retain_network_state(device_id: str, message: dict) -> None:
    """Retain the latest network_state per device (local-mode contract 2026-07-27).

    The robot announces network_state on every relay connect and WiFi rejoin; app
    sessions that connect later still need the latest one (hotspot join info), so
    it's persisted and re-delivered on app connect like an MQTT retained message.
    Fire-and-forget: errors never break WS forwarding.
    """
    event_type = message.get("event") or message.get("type")
    if event_type != "network_state":
        return
    if "device_id" not in message:
        message["device_id"] = device_id
    if "timestamp" not in message:
        message["timestamp"] = datetime.now(timezone.utc).isoformat()
    try:
        db_save_network_state(device_id, message)
        logger.info(f"[NETWORK] Retained network_state for {device_id}: mode={message.get('mode')}")
    except Exception as e:
        logger.error(f"[NETWORK] Failed to retain network_state for {device_id}: {e}")


async def _send_retained_network_state(websocket: WebSocket, device_id: str) -> None:
    """Deliver the retained network_state for a device to a newly connected app.

    Sent with retained=true and no seq, so app-side watermark dedup never eats it.
    """
    try:
        retained = db_get_network_state(device_id)
    except Exception as e:
        logger.error(f"[NETWORK] Failed to load retained network_state for {device_id}: {e}")
        return
    if not retained:
        return
    await _safe_send_json(websocket, {**retained, "retained": True})
    logger.info(f"[NETWORK] Sent retained network_state for {device_id} (mode={retained.get('mode')})")


# ============== B2 Session helpers ==============

async def _sync_robot_schedule_delete(message: dict, device_id: str, owner_id: Optional[str]) -> None:
    """schedule_deleted for a relay-made mission (robot sends mission_id): drop it from `missions` too."""
    data = message.get("data") if isinstance(message.get("data"), dict) else {}
    if message.get("success", data.get("success", True)) is False:
        return
    mission_id = message.get("mission_id") or data.get("mission_id")
    if not isinstance(mission_id, str) or not mission_id:
        return
    dog_id = message.get("dog_id") or data.get("dog_id")
    from app.services import settings_service
    await settings_service.remove_mission_deleted_on_robot(owner_id, device_id, mission_id,
                                                           dog_id if isinstance(dog_id, str) else None)


async def _safe_send_json(ws: WebSocket, payload: dict) -> bool:
    """Best-effort send_json — swallow errors (the socket may already be closing)."""
    try:
        await ws.send_json(payload)
        return True
    except Exception:
        return False


async def _safe_close(ws: WebSocket, code: int, reason: str = "") -> None:
    """Best-effort close — swallow errors."""
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


async def _notify_robot_session_ended(
    manager: ConnectionManager,
    device_id: str,
    session_id: str,
    reason: str,
) -> None:
    """Send session_ended frame to the robot for the given device (B2.2/B2.3/B2.5)."""
    if not device_id:
        return
    await manager.send_to_robot(device_id, {
        "type": "session_ended",
        "session_id": session_id,
        "reason": reason,
    })


async def _supersede_session(
    manager: ConnectionManager,
    user_id: str,
    device_id: str,
    new_session_id: str,
    existing: Optional[dict],
    new_ws: WebSocket,
) -> None:
    """Close the socket of a prior session for (user_id, device_id) (B2.2).

    The caller has already registered the new session, so the old socket's own
    cleanup finds the new entry and leaves it alone. Same session_id = the same
    app instance resuming its socket: the old socket is still closed, but the
    robot is not told the session ended (its video stays up).
    """
    if not existing or existing["ws"] is new_ws:
        return

    old_session_id = existing["session_id"]
    old_ws = existing["ws"]
    resumed = old_session_id == new_session_id

    if resumed:
        logger.info(
            f"[SESSION] Resume: user={user_id} device={device_id} session {new_session_id} "
            f"moved to a new socket; closing the old socket, robot not notified"
        )
    else:
        logger.info(
            f"[SESSION] Superseding old session {old_session_id} for user={user_id} "
            f"device={device_id} with new session {new_session_id}"
        )

    await _safe_send_json(old_ws, {
        "type": "session_superseded",
        "by": new_session_id,
    })
    await _safe_close(old_ws, WS_CLOSE_SESSION_SUPERSEDED, "session_superseded")
    if not resumed:
        await _close_webrtc_for_socket(manager, old_ws, "relay:superseded")
        await _notify_robot_session_ended(manager, device_id, old_session_id, "superseded")


async def _heartbeat_watchdog(
    manager: ConnectionManager,
    user_id: str,
    device_id: str,
    session_id: str,
    websocket: WebSocket,
) -> None:
    """Watchdog task: closes the WS with 4002 if no ping within SESSION_HEARTBEAT_TIMEOUT_SECONDS (B2.3)."""
    try:
        while True:
            await asyncio.sleep(SESSION_HEARTBEAT_CHECK_INTERVAL)
            session = manager.get_session(user_id, device_id)
            if not session or session["session_id"] != session_id or session["ws"] is not websocket:
                # Session has been replaced (even under the same id) or removed
                return
            elapsed = (datetime.now(timezone.utc) - session["last_ping_at"]).total_seconds()
            if elapsed > SESSION_HEARTBEAT_TIMEOUT_SECONDS:
                logger.warning(
                    f"[SESSION] Heartbeat timeout for user={user_id} device={device_id} "
                    f"session={session_id} (elapsed={elapsed:.1f}s)"
                )
                await _close_webrtc_for_socket(manager, websocket, "relay:heartbeat-timeout")
                await _safe_close(session["ws"], WS_CLOSE_HEARTBEAT_TIMEOUT, "heartbeat_timeout")
                await _notify_robot_session_ended(manager, device_id, session_id, "heartbeat_timeout")
                manager.remove_session(user_id, device_id, session_id, websocket)
                return
    except asyncio.CancelledError:
        return


async def _close_webrtc_for_socket(manager: ConnectionManager, websocket: WebSocket, reason: str) -> None:
    """End every video routed to this app socket and tell the robot (webrtc_close + reason).

    Needed since WebRTC ids differ from WS session ids: the robot can no longer
    match a session_ended to its video, so the relay closes the video explicitly.
    """
    for sid, s in list(webrtc_sessions.items()):
        if s.get("app_ws") is websocket:
            webrtc_sessions.pop(sid, None)
            await manager.close_webrtc_session(sid, s.get("device_id"), reason=reason)


def _resolve_app_webrtc_id(
    manager: ConnectionManager,
    user_id: str,
    device_id: str,
    ws_session_id: str,
    frame_session_id: Optional[str],
) -> Optional[str]:
    """Map an app signaling frame's session_id to a WebRTC session id, or None to drop it.

    - an id the relay issued to this user (webrtc_credentials) → used as is;
    - no id, or the WS session_id (app builds from before per-request ids) →
      the device's current video, if it belongs to this user;
    - anything else (an earlier video's id) → dropped.
    """
    if frame_session_id and frame_session_id != ws_session_id:
        routed = webrtc_sessions.get(frame_session_id)
        if routed is not None and routed.get("user_id") == user_id:
            return frame_session_id
        return None
    current = manager.webrtc_sessions.get(device_id)
    if current and webrtc_sessions.get(current, {}).get("user_id") == user_id:
        return current
    return frame_session_id or ws_session_id


def _is_signaling_session_current(
    manager: ConnectionManager,
    device_id: str,
    frame_session_id: Optional[str],
) -> bool:
    """B2.4 — for a robot→app signaling frame, verify the frame's session_id
    is a live WebRTC session of this device (the relay mints one per
    webrtc_request). Frames missing a session_id are passed through to preserve
    compatibility with older robot firmware. The WS-session comparison below is
    kept for any session created before per-request ids.
    """
    if not frame_session_id:
        return True
    routed = webrtc_sessions.get(frame_session_id)
    if routed is not None:
        return routed.get("device_id") == device_id
    owner_id = manager.get_device_owner(device_id)
    if not owner_id:
        return True
    current = manager.get_session(owner_id, device_id)
    if current is None:
        return False
    return current["session_id"] == frame_session_id


async def _await_session_hello(
    websocket: WebSocket,
    expected_user_id: str,
) -> Optional[dict]:
    """Wait up to SESSION_HELLO_TIMEOUT_SECONDS for the session_hello frame.

    Validates frame shape and that user_id matches the bearer token. On any failure,
    sends an error explanation, closes with 4000, and returns None.
    """
    try:
        raw = await asyncio.wait_for(
            websocket.receive_text(),
            timeout=SESSION_HELLO_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(f"[SESSION] session_hello timeout for user {expected_user_id}")
        await _safe_send_json(websocket, {
            "type": "error",
            "code": "SESSION_HELLO_TIMEOUT",
            "message": f"session_hello not received within {SESSION_HELLO_TIMEOUT_SECONDS}s",
        })
        await _safe_close(websocket, WS_CLOSE_HELLO_FAILED, "session_hello_timeout")
        return None
    except WebSocketDisconnect:
        return None

    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(f"[SESSION] session_hello: invalid JSON from user {expected_user_id}")
        await _safe_close(websocket, WS_CLOSE_HELLO_FAILED, "session_hello_invalid")
        return None

    if message.get("type") != "session_hello":
        logger.warning(
            f"[SESSION] First frame from user {expected_user_id} was not session_hello: "
            f"type={message.get('type')!r}"
        )
        await _safe_send_json(websocket, {
            "type": "error",
            "code": "SESSION_HELLO_REQUIRED",
            "message": "first frame must be session_hello",
        })
        await _safe_close(websocket, WS_CLOSE_HELLO_FAILED, "session_hello_required")
        return None

    session_id = message.get("session_id")
    device_id = message.get("device_id")
    claimed_user_id = message.get("user_id")

    if not session_id or not device_id or not claimed_user_id:
        logger.warning(
            f"[SESSION] session_hello missing required fields: "
            f"session_id={bool(session_id)} device_id={bool(device_id)} user_id={bool(claimed_user_id)}"
        )
        await _safe_close(websocket, WS_CLOSE_HELLO_FAILED, "session_hello_missing_fields")
        return None

    if claimed_user_id != expected_user_id:
        logger.warning(
            f"[SESSION] session_hello user_id mismatch: token={expected_user_id} "
            f"hello={claimed_user_id}"
        )
        await _safe_close(websocket, WS_CLOSE_HELLO_FAILED, "session_hello_user_mismatch")
        return None

    return {
        "session_id": session_id,
        "device_id": device_id,
        "user_id": claimed_user_id,
        "last_seen_seq": message.get("last_seen_seq", 0),
    }


# ============== WebRTC Signaling Handlers ==============

# Normalized signaling type names for forwarding logs
_SIGNALING_LOG_NAMES = {
    "webrtc_request": "register",
    "webrtc_offer": "offer",
    "webrtc_answer": "answer",
    "webrtc_ice": "ice-candidate",
    "webrtc_close": "close",
}


def log_signaling_forward(source: str, destination: str, message: dict) -> None:
    """Log a forwarded WebRTC signaling message for latency diagnostics.

    Records relay-side timestamp, direction, normalized message type, and
    serialized payload size. Pure logging — does not alter forwarding behavior.
    """
    raw_type = message.get("type", "unknown")
    msg_type = _SIGNALING_LOG_NAMES.get(raw_type, raw_type)
    try:
        size = len(json.dumps(message).encode("utf-8"))
    except (TypeError, ValueError):
        size = -1
    logger.info(
        f"[SIGNAL] ts={datetime.now(timezone.utc).isoformat()} "
        f"src={source} dst={destination} type={msg_type} "
        f"size={size}B session={message.get('session_id')}"
    )


async def handle_webrtc_request(
    websocket: WebSocket,
    message: dict,
    user_id: str,
    manager: ConnectionManager
):
    """App requests video stream from robot.

    The relay mints a new WebRTC session_id for every request and returns it in
    webrtc_credentials; the app uses it on answer, ICE and close (not the WS session_id).
    """
    # Mark inbound receipt before any processing — paired with the outbound
    # [SIGNAL] forward log, this gives the relay's request processing delta.
    logger.info(
        f"[SIGNAL] ts={datetime.now(timezone.utc).isoformat()} "
        f"src=app:{user_id} inbound=register session={message.get('session_id')}"
    )

    device_id = message.get("device_id")

    if not device_id:
        # Default to first owned device
        user_devices = manager.get_user_devices(user_id)
        if user_devices:
            device_id = user_devices[0]

    if not device_id:
        await websocket.send_json({
            "type": "error",
            "code": "NO_DEVICE",
            "message": "No device specified and no devices paired"
        })
        return

    # Verify user owns this device
    owner = manager.get_device_owner(device_id)
    if owner != user_id:
        await websocket.send_json({
            "type": "error",
            "code": "NOT_AUTHORIZED",
            "message": "Not authorized to access this device"
        })
        return

    # Check if robot is online
    if not manager.is_robot_online(device_id):
        await websocket.send_json({
            "type": "error",
            "code": "DEVICE_OFFLINE",
            "message": "Device is offline"
        })
        return

    # A new WebRTC session_id for every request (independent of the WS session_id),
    # so a late close / answer / ICE for an earlier video can never hit this one.
    # Any prior video on the device is closed with reason relay:new-request.
    # The app takes the id from webrtc_credentials and sends it on answer, ICE and close.
    session_id = await manager.create_webrtc_session(device_id, user_id)

    # Clean any stale routing entries for this device (different session_id).
    old_session_ids = [
        sid for sid, s in webrtc_sessions.items()
        if s.get("device_id") == device_id and sid != session_id
    ]
    for old_sid in old_session_ids:
        webrtc_sessions.pop(old_sid, None)
        logger.info(f"[WEBRTC] Removed stale routing entry {old_sid} for device {device_id}")

    # Generate TURN credentials with 24-hour TTL
    settings = get_settings()
    try:
        ice_servers = await turn_service.generate_credentials(ttl=settings.turn_credential_ttl)
        logger.info(f"[TURN] Generated credentials for WebRTC session {session_id}, TTL={settings.turn_credential_ttl}s")
    except Exception as e:
        logger.error(f"TURN credential generation failed: {e}")
        # Roll back session tracking on failure
        await manager.close_webrtc_session(session_id, device_id, reason="relay:turn-error")
        await websocket.send_json({
            "type": "error",
            "code": "TURN_ERROR",
            "message": f"Failed to generate TURN credentials: {str(e)}"
        })
        return

    # Track session in routing table
    webrtc_sessions[session_id] = {
        "app_ws": websocket,
        "device_id": device_id,
        "user_id": user_id,
        "created_at": datetime.now(timezone.utc)
    }

    # Send credentials to app
    await websocket.send_json({
        "type": "webrtc_credentials",
        "session_id": session_id,
        "ice_servers": ice_servers.get("iceServers", ice_servers)
    })

    # Forward request to robot with credentials
    await manager.send_to_robot(device_id, {
        "type": "webrtc_request",
        "session_id": session_id,
        "ice_servers": ice_servers.get("iceServers", ice_servers)
    })

    log_signaling_forward("app", f"robot:{device_id}", message)
    logger.info(f"[WEBRTC] Session {session_id} initiated: user {user_id} -> device {device_id}")
    logger.info(f"[WEBRTC] Routing table entries: {len(webrtc_sessions)}, Manager active sessions: {manager.webrtc_sessions}")


async def handle_webrtc_offer(message: dict, device_id: str, manager: ConnectionManager):
    """Forward WebRTC offer from robot to app."""
    session_id = message.get("session_id")
    session = webrtc_sessions.get(session_id)

    logger.info(f"[WEBRTC] Offer from device {device_id}, session {session_id}, active device session: {manager.webrtc_sessions.get(device_id)}")

    if session and session["app_ws"] and session["device_id"] == device_id:
        try:
            await session["app_ws"].send_json(message)
            log_signaling_forward(f"robot:{device_id}", f"app:{session['user_id']}", message)
            logger.info(f"[WEBRTC] Forwarded offer for session {session_id}")
        except Exception as e:
            logger.error(f"[WEBRTC] Failed to forward offer for session {session_id}: {e}")
    else:
        logger.warning(f"[WEBRTC] Ignoring offer for unknown/stale session {session_id}")


async def handle_webrtc_answer(message: dict, user_id: str, manager: ConnectionManager):
    """Forward WebRTC answer from app to robot."""
    session_id = message.get("session_id")
    session = webrtc_sessions.get(session_id)

    logger.info(f"[WEBRTC] Answer from user {user_id}, session {session_id}")

    if session and session["user_id"] == user_id:
        device_id = session["device_id"]
        success = await manager.send_to_robot(device_id, message)
        if success:
            log_signaling_forward(f"app:{user_id}", f"robot:{device_id}", message)
            logger.info(f"[WEBRTC] Forwarded answer for session {session_id} to device {device_id}")
        else:
            logger.error(f"[WEBRTC] Failed to forward answer for session {session_id}")
    else:
        logger.warning(f"[WEBRTC] Ignoring answer for unknown/stale session {session_id}")


async def handle_webrtc_ice(
    message: dict,
    from_type: str,
    identifier: str,
    manager: ConnectionManager
):
    """Forward ICE candidate to the other peer."""
    session_id = message.get("session_id")
    session = webrtc_sessions.get(session_id)

    if not session:
        logger.debug(f"[WEBRTC] ICE candidate for unknown session {session_id} from {from_type} {identifier}")
        return

    if from_type == "robot":
        # From robot, forward to app
        if session["device_id"] == identifier and session["app_ws"]:
            try:
                await session["app_ws"].send_json(message)
                log_signaling_forward(f"robot:{identifier}", f"app:{session['user_id']}", message)
            except Exception as e:
                logger.error(f"[WEBRTC] Failed to forward ICE to app: {e}")
    else:
        # From app, forward to robot
        if session["user_id"] == identifier:
            device_id = session["device_id"]
            await manager.send_to_robot(device_id, message)
            log_signaling_forward(f"app:{identifier}", f"robot:{device_id}", message)


async def handle_webrtc_close(message: dict, manager: ConnectionManager):
    """Clean up WebRTC session. Only notifies robot if this is the active session for the device."""
    session_id = message.get("session_id")
    # Close reason ("app:<trigger>", ...): plain string, passed through to app and robot.
    reason = message.get("reason")
    reason = reason.strip()[:100] if isinstance(reason, str) and reason.strip() else None
    session = webrtc_sessions.pop(session_id, None)

    if session:
        device_id = session["device_id"]
        active_session = manager.webrtc_sessions.get(device_id)
        is_active = active_session == session_id

        logger.info(f"[WEBRTC] Close requested for session {session_id} (device {device_id}), reason={reason}, active={is_active}, current active={active_session}")

        # Notify app
        if session["app_ws"]:
            echo = {"type": "webrtc_close", "session_id": session_id}
            if reason:
                echo["reason"] = reason
            try:
                await session["app_ws"].send_json(echo)
                log_signaling_forward("relay", f"app:{session['user_id']}", echo)
            except Exception:
                pass

        # Only notify robot and clean up manager tracking if this is the active session
        # Stale session closes should NOT trigger robot mode revert
        if is_active:
            await manager.close_webrtc_session(session_id, device_id, reason=reason)
            logger.info(f"[WEBRTC] Active session {session_id} closed for device {device_id}")
        else:
            logger.info(f"[WEBRTC] Stale session {session_id} cleaned from routing table (device {device_id} active session unaffected)")
    else:
        logger.warning(f"[WEBRTC] Close requested for unknown session {session_id}, reason={reason}")


def cleanup_sessions_for_websocket(websocket: WebSocket, manager: ConnectionManager = None):
    """Remove all WebRTC sessions associated with a websocket."""
    sessions_to_remove = []
    for session_id, session in webrtc_sessions.items():
        if session.get("app_ws") == websocket:
            sessions_to_remove.append((session_id, session.get("device_id")))

    for session_id, device_id in sessions_to_remove:
        webrtc_sessions.pop(session_id, None)
        # Also clean manager tracking if this was the active session
        if manager and device_id and manager.webrtc_sessions.get(device_id) == session_id:
            del manager.webrtc_sessions[device_id]
            logger.info(f"[WEBRTC] Removed active session {session_id} for device {device_id} (app disconnect)")
        else:
            logger.info(f"[WEBRTC] Removed routing entry {session_id} (app disconnect)")

    if manager:
        logger.info(f"[WEBRTC] Active sessions after app cleanup: {manager.webrtc_sessions}")


def cleanup_sessions_for_device(device_id: str, manager: ConnectionManager = None):
    """Remove all WebRTC sessions associated with a device."""
    sessions_to_remove = []
    for session_id, session in webrtc_sessions.items():
        if session.get("device_id") == device_id:
            sessions_to_remove.append(session_id)

    for session_id in sessions_to_remove:
        webrtc_sessions.pop(session_id, None)
        logger.info(f"[WEBRTC] Removed routing entry {session_id} (device {device_id} disconnect)")

    # Also clean manager tracking
    if manager and device_id in manager.webrtc_sessions:
        removed_session = manager.webrtc_sessions.pop(device_id)
        logger.info(f"[WEBRTC] Removed active session {removed_session} for device {device_id} (device disconnect)")

    if manager:
        logger.info(f"[WEBRTC] Active sessions after device cleanup: {manager.webrtc_sessions}")


# ============== WebSocket Endpoints ==============

@router.websocket("/ws/device")
async def websocket_device_endpoint(
    websocket: WebSocket,
    device_id: str = Query(None),
    sig: str = Query(None),
    timestamp: str = Query(None),
    settings: Settings = Depends(get_settings),
    manager: ConnectionManager = Depends(get_connection_manager)
):
    """
    WebSocket endpoint for robot devices.
    Robots connect with their device_id and HMAC signature.

    Supports two auth methods:
    1. Query params: /ws/device?device_id=xxx&sig=xxx&timestamp=xxx
    2. Headers: X-Device-ID, X-Signature, X-Timestamp

    Signature is HMAC-SHA256(device_id + timestamp, device_secret)
    """
    # Try to get credentials from headers if not in query params
    if not device_id:
        device_id = websocket.headers.get("x-device-id")
    if not sig:
        sig = websocket.headers.get("x-signature")
    if not timestamp:
        timestamp = websocket.headers.get("x-timestamp")

    # Validate we have required params
    if not device_id or not sig:
        logger.warning(f"Missing device_id or sig. device_id={device_id}, sig={bool(sig)}")
        await websocket.close(code=4000, reason="Missing device_id or sig parameter")
        return

    # Log what we received for debugging
    logger.info(f"Device auth attempt: device_id={device_id}, timestamp={timestamp}, sig={sig[:16]}...")

    # Use per-device secret if stored, otherwise fall back to global
    device_secret = db_get_device_secret(device_id) or settings.device_secret

    # Verify device signature - try with timestamp first, then without
    sig_valid = verify_device_signature_with_timestamp(device_id, timestamp, sig, device_secret)

    if not sig_valid:
        logger.warning(f"Signature verification failed for {device_id}")
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Invalid device signature")
        return

    logger.info(f"Device {device_id} authenticated successfully")

    # Get owner from database (authoritative source for pairings)
    owner_id = db_get_device_owner(device_id)
    if owner_id:
        logger.info(f"Device {device_id} paired to user {owner_id} (from DB)")
    else:
        logger.warning(f"Device {device_id} has no owner in database")

    # Extract client IP
    client_ip = get_client_ip(websocket)

    # Never block a robot: ensure its owner has a dog (placeholder if needed)
    # before the profiles push below, so the robot learns its dog_id on connect.
    from app.services import pairing
    pairing.device_dog_ids(device_id)

    # Connect the robot
    await manager.connect_robot(websocket, device_id, owner_id, ip=client_ip)
    update_device_online_status(device_id, True)
    from app.services import robot_state
    robot_state.on_robot_connected(device_id)   # robot_online, E2 push, pending select_dog

    # Broadcast robot_connected event to owner's apps
    owner_id = manager.get_device_owner(device_id)
    if owner_id:
        await manager.send_to_user_apps(owner_id, {
            "type": "event",
            "event": "robot_connected",
            "device_id": device_id,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
        await manager.send_to_user_apps(owner_id, {
            "type": "robot_status",
            "device_id": device_id,
            "online": True
        })
        logger.info(f"Broadcast robot_connected and robot_status online=true for {device_id} to user {owner_id}")

        # Voice-agent boot hook (Dec 9 demo build, 2026-11-06): fire-and-forget, the
        # agent debounces reconnect storms and speaks the greeting + yesterday's roll-up.
        try:
            from app.services.notify_service import notify_agent
            notify_agent("robot_connected", device_id, owner_id, None, {}, None)
        except Exception as e:
            logger.debug(f"[AGENT-HOOK] robot_connected hook failed: {e}")

        # Initial dog-profile sync (dog-id contract 2026-07-12): give the robot the
        # canonical dog_id/aruco_id snapshot as soon as it connects, so it can key its
        # store on the app id before any events flow.
        try:
            from app.routers.dogs import push_profiles_to_device
            await push_profiles_to_device(device_id, owner_id)
        except Exception as e:
            logger.warning(f"[DOG-SYNC] initial profiles push to {device_id} failed: {e}")

        # Voice-command catch-up (contract 2026-07-30): re-push every stored
        # voice_command_updated so uploads made while the robot was offline
        # arrive now. Idempotent on the robot side.
        try:
            from app.routers.voice_commands import replay_voice_commands_to_device
            await replay_voice_commands_to_device(device_id, owner_id)
        except Exception as e:
            logger.warning(f"[VOICE-CMD] connect replay to {device_id} failed: {e}")

    try:
        while True:
            # Receive message from robot
            data = await websocket.receive_text()

            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                logger.warning(f"Invalid JSON from robot {device_id}: {data}")
                continue

            msg_type = message.get("type")
            if _is_retired_frame(message):
                continue
            _normalize_robot_event(message)

            # Buffer event for offline replay (stamps seq/ts_server in-place)
            maybe_buffer_event(device_id, message)

            # Retain latest network_state for late-connecting app sessions
            _maybe_retain_network_state(device_id, message)

            # Log large payloads with connection health monitoring (P1: Build 34)
            msg_size = len(data)
            if msg_size > LARGE_MESSAGE_THRESHOLD:
                logger.warning(f"[LARGE-MSG] Robot({device_id}): {msg_type}, {msg_size//1024//1024}MB - may affect connection stability")
            elif msg_size > 10000:
                logger.info(f"[LARGE] Robot({device_id}): {msg_type}, ~{msg_size//1000}KB")

            # Handle ping/pong
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            # Handle WebRTC signaling from robot (with B2.4 session_id validation)
            if msg_type in ("webrtc_offer", "webrtc_ice", "webrtc_close"):
                if not _is_signaling_session_current(manager, device_id, message.get("session_id")):
                    logger.warning(
                        f"[SESSION] Dropping {msg_type} from device={device_id} "
                        f"with stale/missing-app-session session_id={message.get('session_id')}"
                    )
                    continue

            if msg_type == "webrtc_offer":
                await handle_webrtc_offer(message, device_id, manager)
                continue

            if msg_type == "webrtc_ice":
                await handle_webrtc_ice(message, "robot", device_id, manager)
                continue

            if msg_type == "webrtc_close":
                await handle_webrtc_close(message, manager)
                continue

            # Handle status_update from robot
            if msg_type == "status_update":
                # Ensure device_id is set
                if "device_id" not in message:
                    message["device_id"] = device_id

                owner_id = manager.get_device_owner(device_id)
                # Log mode field for passthrough verification
                status_mode = message.get("mode") or message.get("data", {}).get("mode")
                from app.services import robot_state
                robot_state.on_status(device_id, _status_fields(message))
                if status_mode:
                    logger.info(f"[STATUS] Robot({device_id}): mode={status_mode} battery={message.get('battery', message.get('data', {}).get('battery', '?'))}")
                if owner_id:
                    await manager.send_to_user_apps(owner_id, message)
                    logger.info(f"[ROUTE] Robot({device_id}) -> App({owner_id}): status_update")
                else:
                    logger.warning(f"[ROUTE] Robot({device_id}) -> ???: status_update (no owner)")
                continue

            # Handle video_ready from robot (may contain large base64 payload)
            if msg_type == "video_ready":
                if "device_id" not in message:
                    message["device_id"] = device_id

                owner_id = manager.get_device_owner(device_id)
                logger.info(f"RELAY: Forwarding video_ready ({msg_size} bytes) to app for device {device_id}")

                maybe_store_event(device_id, owner_id, message)
                if owner_id:
                    delivered = await manager.send_to_user_apps(owner_id, message)
                    if delivered > 0:
                        logger.info(f"[EVENT-OK] video_ready delivered to {delivered} app(s)")
                    else:
                        logger.warning(f"[EVENT-FAIL] video_ready NOT delivered - no apps connected")
                else:
                    logger.warning(f"[ROUTE] Robot({device_id}) -> ???: video_ready (no owner)")
                continue

            # Handle upload result events from robot (Build 34 Task 2)
            if msg_type in ("upload_complete", "upload_error", "upload_result"):
                if "device_id" not in message:
                    message["device_id"] = device_id
                if "timestamp" not in message:
                    message["timestamp"] = datetime.now(timezone.utc).isoformat()

                owner_id = manager.get_device_owner(device_id)
                filename = message.get("filename", "unknown")
                success = message.get("success", False)
                error = message.get("error")

                if success:
                    logger.info(f"[UPLOAD] Success from {device_id}: {filename}")
                else:
                    logger.warning(f"[UPLOAD] Failed from {device_id}: {filename} - {error}")

                maybe_store_event(device_id, owner_id, message)
                if owner_id:
                    delivered = await manager.send_to_user_apps(owner_id, message)
                    if delivered > 0:
                        logger.info(f"[EVENT-OK] {msg_type} delivered to {delivered} app(s) for user {owner_id}")
                    else:
                        logger.warning(f"[EVENT-FAIL] {msg_type} NOT delivered - user {owner_id} has no connected apps")
                else:
                    logger.warning(f"[ROUTE] Robot({device_id}) -> ???: {msg_type} (no owner)")
                continue

            # Handle audio_state events from robot (Build 34 Task 3)
            if msg_type == "audio_state":
                if "device_id" not in message:
                    message["device_id"] = device_id

                owner_id = manager.get_device_owner(device_id)
                state = message.get("state", "unknown")
                logger.info(f"[AUDIO] State from {device_id}: {state}")

                maybe_store_event(device_id, owner_id, message)
                if owner_id:
                    delivered = await manager.send_to_user_apps(owner_id, message)
                    if delivered > 0:
                        logger.info(f"[EVENT-OK] audio_state delivered to {delivered} app(s)")
                    else:
                        logger.warning(f"[EVENT-FAIL] audio_state NOT delivered - no apps connected")
                continue

            # Phase 3 / A3 — Activity event ingest (persist + forward to user's apps)
            # Robot reply to a relay-issued command (amendment 2026-11-06): resolve the
            # awaitable, forward to the owner's apps.
            if msg_type in ("command_result", "photo_ready"):
                await _handle_robot_command_result(device_id, message)
                continue
            if msg_type == "command_ack":
                # L5: an ack for a relay-sent audio_volume (set_volume) wakes its waiter; the ack is
                # still routed on to the owner's apps below, as before
                from app.services import command_results
                command_results.resolve_ack(device_id, message)

            if msg_type == "photo_upload" and message.get("kind") == "frame_sample":   # Frame Feed v1 (F3)
                from frame_feed.api import handle_photo_upload
                await handle_photo_upload(device_id, manager.get_device_owner(device_id), message, websocket)
                continue

            if msg_type == "photo_upload" and _identity_on():   # Dog Identity v1 (C4 / C7)
                await _handle_photo_upload(device_id, message, websocket)
                continue

            if msg_type == "activity_event":
                owner_id = manager.get_device_owner(device_id)
                if not owner_id:
                    logger.warning(f"[ACTIVITY] activity_event from {device_id} dropped (no owner)")
                    continue

                event_type = message.get("type_name") or message.get("event_type") or message.get("activity_type")
                # The robot may put the activity type in `type` itself; that's the message.type
                # we already consumed. Look for explicit nested type fields first; fall back
                # to the payload's `type` if present, then the message's payload sub-key.
                payload = message.get("payload") or {}
                if not event_type:
                    event_type = payload.get("type") if isinstance(payload, dict) else None
                if not event_type:
                    event_type = "unknown"

                ts = message.get("timestamp") or datetime.now(timezone.utc).isoformat()
                event_id = message.get("event_id") or str(uuid.uuid4())

                # Lift dog_id to the row-level column (the robot may nest it inside
                # payload, not just top-level) and keep dog_name/id_method in payload.
                if isinstance(payload, dict):
                    dog_id, payload = _resolve_dog_fields(message, payload)
                else:
                    payload = {"value": payload}
                    dog_id = message.get("dog_id") or None

                try:
                    stored = db_insert_activity_event(
                        event_id=event_id,
                        user_id=owner_id,
                        device_id=device_id,
                        dog_id=dog_id,
                        type=event_type,
                        timestamp=ts,
                        payload=payload,
                    )
                    logger.info(
                        f"[ACTIVITY] Stored {event_type} id={event_id} user={owner_id} "
                        f"device={device_id} dog={dog_id}"
                    )
                except Exception as e:
                    logger.error(f"[ACTIVITY] Failed to persist activity_event: {e}")
                    continue

                # FCM push (contract 2026-07-30) — only on first insert, so a
                # re-sent event id never re-notifies.
                if stored["inserted"]:
                    asyncio.create_task(push_service.notify_activity_event(
                        user_id=owner_id,
                        row_type=event_type,
                        dog_id=dog_id,
                        payload=stored["payload"],
                        event_id=event_id,
                    ))

                # Forward to all of the user's app sessions for live UI update
                forward = {
                    "type": "activity_event",
                    "id": event_id,
                    "device_id": device_id,
                    "dog_id": dog_id,
                    "event_type": event_type,
                    "timestamp": ts,
                    "payload": stored["payload"],
                }
                await manager.send_to_user_apps(owner_id, forward)
                continue

            # Handle schedule events from robot (Build 41 - Schedule Event Verification)
            if msg_type in ("schedule_created", "schedule_updated", "schedule_deleted"):
                if "device_id" not in message:
                    message["device_id"] = device_id
                if "timestamp" not in message:
                    message["timestamp"] = datetime.now(timezone.utc).isoformat()

                owner_id = manager.get_device_owner(device_id)
                schedule_id = message.get("schedule_id", message.get("data", {}).get("schedule_id", "unknown"))

                logger.info(f"[SCHEDULE] {msg_type} from {device_id}: schedule_id={schedule_id}")

                maybe_store_event(device_id, owner_id, message)
                if msg_type == "schedule_deleted":
                    await _sync_robot_schedule_delete(message, device_id, owner_id)
                if owner_id:
                    delivered = await manager.send_to_user_apps(owner_id, message)
                    if delivered > 0:
                        logger.info(f"[SCHEDULE-OK] {msg_type} delivered to {delivered} app(s)")
                    else:
                        logger.warning(f"[SCHEDULE-FAIL] {msg_type} NOT delivered - no apps connected")
                else:
                    logger.warning(f"[SCHEDULE] {msg_type} from {device_id} - no owner found")
                continue

            # Forward events to owner's apps (legacy "event" field format)
            if "event" in message:
                # Add timestamp if not present
                if "timestamp" not in message:
                    message["timestamp"] = datetime.now(timezone.utc).isoformat()

                # Add device_id to help apps identify source
                if "device_id" not in message:
                    message["device_id"] = device_id

                event_name = message.get("event")
                owner_id = manager.get_device_owner(device_id)

                # Enhanced logging for mission events
                if event_name == "mission_progress":
                    data = message.get("data", {})
                    logger.info(f"[MISSION] Progress event from {device_id}: status={data.get('status')} "
                                f"stage={data.get('stage')}/{data.get('total_stages')} "
                                f"mission_type={data.get('mission_type')}")
                    # Build 40: Warn if mission data is empty (diagnostic for debugging)
                    if not data.get("status") and not data.get("action"):
                        logger.warning(
                            f"[MISSION] Empty progress data from {device_id} — "
                            f"fields: status={data.get('status')}, action={data.get('action')}, "
                            f"stage={data.get('stage_number')}/{data.get('total_stages')}"
                        )
                elif event_name in ("bark_detected", "dog_detected", "treat_dispensed"):
                    logger.info(f"[EVENT] {event_name} from {device_id}: {message.get('data', {})}")
                if event_name == "treat_dispensed":
                    get_treat_watchdog().treat_dispensed(device_id)

                # Store event for offline retrieval
                maybe_store_event(device_id, owner_id, message)

                # Auto-persist SG events to activity_events for REST timeline
                _maybe_persist_as_activity(device_id, owner_id, message)

                # App deleted a relay-made schedule on the robot: drop it from the relay's missions too
                if event_name == "schedule_deleted":
                    await _sync_robot_schedule_delete(message, device_id, owner_id)

                # Forward event and verify delivery (P2: Build 34 - Event Forwarding Verification)
                delivered_count = await manager.forward_event_to_owner(device_id, message)
                if event_name in TRACKED_EVENTS:
                    if delivered_count > 0:
                        logger.info(f"[EVENT-OK] {event_name} delivered to {delivered_count} app(s) for user {owner_id}")
                    else:
                        logger.warning(f"[EVENT-FAIL] {event_name} NOT delivered - user {owner_id} has no connected apps")
                else:
                    logger.info(f"[ROUTE] Robot({device_id}) -> App({owner_id}): event={event_name}")
                continue

            # Handle metric_event from robot
            if msg_type == "metric_event":
                owner_id = manager.get_device_owner(device_id)
                if owner_id:
                    dog_id = message.get("dog_id")
                    metric_type = message.get("metric_type")
                    value = message.get("value", 1)
                    mission_type = message.get("mission_type")
                    mission_result = message.get("mission_result")
                    details = message.get("details")

                    # Metric writes are increments (non-idempotent) — a replayed
                    # event must never double-count. Still forwarded to apps.
                    if _is_replayed_duplicate(message):
                        logger.info(f"[DEDUP] Replayed metric_event from {device_id} "
                                    f"(event_id={message.get('event_id')}) — skipping persist")
                    elif dog_id and mission_type and mission_result:
                        db_log_mission(dog_id, owner_id, mission_type, mission_result, details)
                    elif dog_id and metric_type:
                        try:
                            db_log_metric(dog_id, owner_id, metric_type, value)
                        except ValueError as e:
                            logger.warning(f"[METRICS] Invalid metric from robot {device_id}: {e}")
                            continue

                    # Forward to owner's apps
                    message["device_id"] = device_id
                    await manager.send_to_user_apps(owner_id, message)
                    logger.info(f"[ROUTE] Robot({device_id}) -> App({owner_id}): metric_event")
                continue

            # Catch-all: forward any other type-based message to owner's apps
            if msg_type:
                if "device_id" not in message:
                    message["device_id"] = device_id

                owner_id = manager.get_device_owner(device_id)
                maybe_store_event(device_id, owner_id, message)
                if owner_id:
                    await manager.send_to_user_apps(owner_id, message)
                    logger.info(f"[ROUTE] Robot({device_id}) -> App({owner_id}): {msg_type}")
                else:
                    logger.warning(f"[ROUTE] Robot({device_id}) -> ???: {msg_type} (no owner)")

    except WebSocketDisconnect:
        logger.info(f"Robot {device_id} disconnected")
    except Exception as e:
        logger.error(f"Error in robot websocket {device_id}: {e}")
    finally:
        # Clean up WebRTC sessions for this device
        cleanup_sessions_for_device(device_id, manager)

        # Get owner before disconnect clears state
        owner_id = manager.get_device_owner(device_id)

        await manager.disconnect_robot(websocket)
        update_device_online_status(device_id, False)
        from app.services import robot_state
        robot_state.on_robot_disconnected(device_id)

        # Broadcast robot_disconnected event and robot_status offline to owner's apps
        if owner_id:
            await manager.send_to_user_apps(owner_id, {
                "type": "event",
                "event": "robot_disconnected",
                "device_id": device_id,
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            await manager.send_to_user_apps(owner_id, {
                "type": "robot_status",
                "device_id": device_id,
                "online": False
            })
            logger.info(f"Broadcast robot_disconnected and robot_status online=false for {device_id} to user {owner_id}")


@router.websocket("/ws/app")
async def websocket_app_endpoint(
    websocket: WebSocket,
    token: str = Query(...),
    settings: Settings = Depends(get_settings),
    manager: ConnectionManager = Depends(get_connection_manager)
):
    """
    WebSocket endpoint for mobile app clients.
    Apps connect with their JWT token, then send session_hello (B2.2) within 5 seconds.
    """
    # Decode and verify JWT token
    payload = decode_token(token, settings)
    if not payload:
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Invalid or expired token")
        return

    user_id = payload.get("sub")
    if not user_id:
        await websocket.close(code=WS_CLOSE_AUTH_FAILED, reason="Invalid token payload")
        return

    # Extract client IP
    client_ip = get_client_ip(websocket)

    # Connect the app (accepts the WebSocket)
    await manager.connect_app(websocket, user_id, ip=client_ip)

    # B2.2 — wait for the session_hello frame within 5 seconds.
    hello = await _await_session_hello(websocket, expected_user_id=user_id)
    if hello is None:
        await manager.disconnect_app(websocket)
        return

    session_id = hello["session_id"]
    device_id = hello["device_id"]

    # Register this session first (B2.1), then close any prior socket for the same
    # (user_id, device_id) (B2.2). Registering first means the old socket's cleanup,
    # whenever it runs, finds this entry and leaves it (and its video routing) alone.
    existing = manager.get_session(user_id, device_id)
    resumed = bool(existing and existing["session_id"] == session_id)
    manager.register_session(user_id, device_id, session_id, websocket)
    await _supersede_session(manager, user_id, device_id, session_id, existing, websocket)

    # Acknowledge handshake
    await _safe_send_json(websocket, {
        "type": "session_ack",
        "session_id": session_id,
        "device_id": device_id,
    })

    # Start heartbeat watchdog (B2.3)
    heartbeat_task = asyncio.create_task(
        _heartbeat_watchdog(manager, user_id, device_id, session_id, websocket)
    )

    # Check for grace period reconnection
    restored_sessions = manager.cancel_grace_period(user_id)
    if restored_sessions:
        # Restore WebRTC sessions: update app_ws reference to new websocket
        for old_sid, old_device_id in restored_sessions:
            if old_sid in webrtc_sessions:
                webrtc_sessions[old_sid]["app_ws"] = websocket
                logger.info(f"[GRACE] Restored WebRTC session {old_sid} for device {old_device_id}")
                await _safe_send_json(websocket, {
                    "type": "session_restored",
                    "session_id": old_sid,
                    "device_id": old_device_id,
                })
        logger.info(f"[GRACE] User {user_id} reconnected, restored {len(restored_sessions)} session(s)")

    # Send connection acknowledgment
    await _safe_send_json(websocket, {
        "type": "auth_result",
        "success": True,
        "user_id": user_id
    })

    # Send current status of user's paired devices and notify robots that user is online
    user_devices = manager.get_user_devices(user_id)
    for paired_device_id in user_devices:
        await _safe_send_json(websocket, {
            "type": "robot_status",
            "device_id": paired_device_id,
            "online": manager.is_robot_online(paired_device_id)
        })
        # Notify robot that user has connected (if robot is online). Not on a
        # same-session resume of this device: the robot already knows this app.
        if resumed and paired_device_id == device_id:
            logger.info(f"[CONNECT] Resume of session {session_id}: user_connected not resent to robot {paired_device_id}")
        elif manager.is_robot_online(paired_device_id):
            await manager.send_to_robot(paired_device_id, {
                "type": "user_connected",
                "user_id": user_id
            })
            logger.info(f"[CONNECT] Sent user_connected to robot {paired_device_id} for user {user_id} from {client_ip}")

    # ROBOT-STATE v2 (E2): the state of every paired robot on client connect
    from app.services import robot_state
    await robot_state.send_all_to_app(websocket.send_json, user_devices)

    # Deliver retained network_state for the session's device (local-mode
    # contract 2026-07-27) — unconditional, so an app connecting after a relay
    # restart while the robot sits offline in AP mode still gets hotspot info.
    await _send_retained_network_state(websocket, device_id)

    # Replay buffered events for the device. The client watermark is combined
    # with the server-side delivered watermark so an app that always reconnects
    # with last_seen_seq=0 doesn't get the same alerts re-delivered every time.
    last_seen_seq = hello.get("last_seen_seq", 0)
    device_buf = replay_manager.get(device_id)
    if device_buf:
        # Send latest battery snapshot if available
        battery = device_buf.get_latest_battery()
        if battery:
            await _safe_send_json(websocket, {
                "type": "battery_snapshot",
                "device_id": device_id,
                **battery,
            })
        # Replay missed events
        replay_from = max(last_seen_seq, replay_manager.delivered_watermark(user_id, device_id))
        events = device_buf.replay_since(replay_from)
        for entry in events:
            payload = entry["payload"]
            await _safe_send_json(websocket, {
                **payload,
                "id": payload.get("event_id"),
                "seq": entry["seq"],
                "ts_server": entry["ts_server"],
                "buffered": True,
            })
        if events:
            replay_manager.advance_delivered(user_id, device_id, max(e["seq"] for e in events))
            logger.info(
                f"[REPLAY] Sent {len(events)} buffered events to user {user_id} for device {device_id} "
                f"(last_seen_seq={last_seen_seq}, replay_from={replay_from})"
            )

    # Send today's metrics for each of the user's dogs
    try:
        user_dogs = get_user_dogs(user_id)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for dog in user_dogs:
            dog_metrics = db_get_metrics(dog["id"], user_id, today)
            dog_metrics.pop("dog_id", None)
            await _safe_send_json(websocket, {
                "type": "metrics_sync",
                "dog_id": dog["id"],
                "metrics": dog_metrics,
            })
    except Exception as e:
        logger.error(f"[METRICS] Failed to send metrics_sync to user {user_id}: {e}")

    try:
        while True:
            # Receive message from app
            data = await websocket.receive_text()

            # Track activity for grace period
            manager.update_activity(user_id)

            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                logger.warning(f"Invalid JSON from app user {user_id}: {data}")
                continue

            msg_type = message.get("type")

            # Log large payloads with connection health monitoring (P1: Build 34)
            msg_size = len(data)

            # Reject messages over 1MB - use HTTP upload instead (Build 38)
            if msg_size > MAX_WEBSOCKET_MESSAGE_SIZE:
                logger.warning(f"[REJECTED] Message too large from App({user_id}): {msg_size//1024}KB, type={msg_type or message.get('command')}")
                await websocket.send_json({
                    "type": "error",
                    "code": "MESSAGE_TOO_LARGE",
                    "message": f"Message too large ({msg_size//1024}KB). Use HTTP upload for files over 1MB. See POST /api/music/upload"
                })
                continue

            if msg_size > LARGE_MESSAGE_THRESHOLD:
                logger.warning(f"[LARGE-MSG] App({user_id}): {msg_type or message.get('command')}, {msg_size//1024//1024}MB - may affect connection stability")
            elif msg_size > 10000:
                logger.info(f"[LARGE] App({user_id}): {msg_type or message.get('command')}, ~{msg_size//1000}KB")

            # Handle ping/pong (B2.3 — refresh heartbeat)
            if msg_type == "ping":
                manager.update_ping(user_id, device_id, session_id)
                await websocket.send_json({"type": "pong"})
                continue

            # B2.5 — graceful client_closing
            if msg_type == "client_closing":
                logger.info(f"[SESSION] client_closing from user={user_id} device={device_id} session={session_id}")
                # Only tell the robot if this socket still owns the session (not a replaced one).
                if manager.remove_session(user_id, device_id, session_id, websocket):
                    await _close_webrtc_for_socket(manager, websocket, "relay:client-closing")
                    await _notify_robot_session_ended(manager, device_id, session_id, "client_closing")
                await _safe_close(websocket, 1000, "client_closing")
                return

            # B2.4 — signaling frames carry the WebRTC session_id from webrtc_credentials
            # (one per request). webrtc_request needs none: the relay mints it.
            if msg_type in SIGNALING_TYPES and msg_type != "webrtc_request":
                frame_session_id = message.get("session_id")
                resolved = _resolve_app_webrtc_id(manager, user_id, device_id, session_id, frame_session_id)
                if resolved is None:
                    logger.warning(
                        f"[SESSION] Dropping {msg_type} from user={user_id} device={device_id} "
                        f"for unknown/ended video session_id={frame_session_id} "
                        f"(current video={manager.webrtc_sessions.get(device_id)}), reason={message.get('reason')}"
                    )
                    continue
                message["session_id"] = resolved

            # Handle debug_log from app - log to server, don't forward
            if msg_type == "debug_log":
                tag = message.get("tag", "APP")
                msg = message.get("message", "")
                logger.info(f"[APP-DEBUG][{tag}] {msg}")
                continue

            # Handle get_status request
            if msg_type == "get_status":
                # Use a local name — do NOT clobber the connection-scoped device_id,
                # which keys this session for update_ping()/the heartbeat watchdog.
                status_device_id = message.get("device_id")
                if status_device_id:
                    device_paired = manager.get_device_owner(status_device_id) == user_id
                    robot_online = manager.is_robot_online(status_device_id)
                    await websocket.send_json({
                        "type": "status_response",
                        "device_id": status_device_id,
                        "device_paired": device_paired,
                        "robot_online": robot_online,
                        "asleep": device_paired and sleep_wake.is_asleep(status_device_id),
                    })
                    logger.info(f"[ROUTE] App({user_id}) get_status: device={status_device_id}, paired={device_paired}, online={robot_online}")
                continue

            # Handle WebRTC signaling from app
            if msg_type == "webrtc_request":
                await handle_webrtc_request(websocket, message, user_id, manager)
                continue

            if msg_type == "webrtc_answer":
                await handle_webrtc_answer(message, user_id, manager)
                continue

            if msg_type == "webrtc_ice":
                await handle_webrtc_ice(message, "app", user_id, manager)
                continue

            if msg_type == "webrtc_close":
                await handle_webrtc_close(message, manager)
                continue

            # Handle commands to robots
            if "command" in message:
                cmd_type = message.get("command")
                is_drive_cmd = cmd_type in DRIVE_COMMANDS

                # Rate limit check — skip for drive commands (stale check handles flooding)
                if not is_drive_cmd:
                    rate_limit_reason = manager.check_rate_limit(user_id, cmd_type, ip=client_ip)
                    if rate_limit_reason:
                        await websocket.send_json({
                            "type": "error",
                            "code": "RATE_LIMITED",
                            "message": rate_limit_reason
                        })
                        continue

                # Skip stale check for upload commands (large files take time to prepare)
                is_upload_cmd = cmd_type in ("upload_song", "audio_upload", "upload_audio", "upload_file")
                if is_upload_cmd:
                    filename = message.get("filename", message.get("data", {}).get("filename", "unknown"))
                    logger.info(f"[UPLOAD] Received {cmd_type} from App({user_id}): {filename}, size={msg_size//1024}KB")

                # Check for stale commands (older than 2 seconds) - skip for uploads
                if not is_upload_cmd:
                    stale, age_ms = is_stale_command(message)
                    if stale:
                        if not is_drive_cmd:
                            logger.warning(f"[STALE] Dropping stale command from App({user_id}): {cmd_type} (age={age_ms}ms)")
                        await websocket.send_json({
                            "type": "error",
                            "code": "STALE_COMMAND",
                            "message": f"Command too old ({age_ms}ms), dropped"
                        })
                        continue

                # Get target device - check "device_id" first, then "target_device"
                target_device = message.get("device_id") or message.get("target_device")
                # Remove routing fields before forwarding to robot
                message.pop("device_id", None)
                message.pop("target_device", None)

                if not target_device:
                    # Default to first owned device
                    user_devices = manager.get_user_devices(user_id)
                    if user_devices:
                        target_device = user_devices[0]
                        if not is_drive_cmd:
                            logger.info(f"[ROUTE] No device specified, defaulting to: {target_device}")

                if not target_device:
                    await websocket.send_json({
                        "type": "error",
                        "code": "NO_DEVICE",
                        "message": "No target device specified and no devices paired"
                    })
                    logger.warning(f"[ROUTE] App({user_id}) -> ???: {cmd_type} (no device)")
                    continue

                handled, on_sent, on_fail = await _app_command_preflight(websocket, user_id, target_device, message)
                if handled:
                    continue

                # Forward command to robot
                success = await manager.forward_command_to_robot(user_id, target_device, message, ip=client_ip,
                                                                 on_sent=on_sent, on_fail=on_fail)

                if success:
                    if is_drive_cmd:
                        logger.debug(f"[ROUTE] App({user_id}) -> Robot({target_device}): {cmd_type}")
                    else:
                        logger.info(f"[ROUTE] App({user_id}) -> Robot({target_device}): {cmd_type}")
                    # Build 41: Enhanced logging for mission commands
                    if cmd_type == "start_mission":
                        mission_type = message.get("mission_type", message.get("data", {}).get("mission_type", "unknown"))
                        logger.info(f"[MISSION-CMD] start_mission sent to {target_device}: mission_type={mission_type}")
                    # Build 43: Enhanced logging for set_mode commands (mode-switching diagnostics)
                    if cmd_type == "set_mode":
                        mode_data = message.get("data", {})
                        logger.info(
                            f"[SET_MODE] user={user_id} device={target_device} "
                            f"mode={mode_data.get('mode')} source={mode_data.get('source')} "
                            f"app_ts={mode_data.get('timestamp')} "
                            f"relay_ts={datetime.now(timezone.utc).isoformat()} ip={client_ip}"
                        )
                    # Build 48: treat_counter_set routing verification
                    if cmd_type == "treat_counter_set":
                        logger.info(f"RELAY: Routing treat_counter_set to device {target_device}")
                    # 2026-11-09: the app's Settings treat limit rides in mission_config {daily_limit_enabled,
                    # daily_limit}; mirror the final value into treat_schedule (robot + AI assistants read it).
                    if cmd_type == "mission_config":
                        settings_service.sync_app_daily_limit(user_id, message)
                    # Tell the app if the robot never confirms the treat (silent robot-side refusal)
                    if cmd_type == "dispense_treat":
                        get_treat_watchdog().app_treat_sent(user_id, target_device, message, manager.send_to_user_apps)
                else:
                    # Check why it failed
                    if not manager.is_robot_online(target_device):
                        from app.services import robot_state
                        await _safe_send_json(websocket, robot_state.command_result_frame(
                            target_device, cmd_type, message.get("command_id"), robot_state.ERR_OFFLINE))
                        logger.warning(f"[ROUTE] App({user_id}) -> Robot({target_device}): {cmd_type} FAILED (offline)")
                    else:
                        await websocket.send_json({
                            "type": "error",
                            "code": "FORWARD_FAILED",
                            "message": f"Failed to forward command to device {target_device}"
                        })
                        logger.warning(f"[ROUTE] App({user_id}) -> Robot({target_device}): {cmd_type} FAILED (not authorized)")

    except WebSocketDisconnect:
        logger.info(f"App disconnected for user {user_id}")
    except Exception as e:
        logger.error(f"Error in app websocket for user {user_id}: {e}")
    finally:
        # Cancel heartbeat watchdog and clear our entry from the session table.
        heartbeat_task.cancel()
        # Only our own entry: a socket that resumed this session_id keeps its entry.
        manager.remove_session(user_id, device_id, session_id, websocket)

        # Collect WebRTC session data for this websocket BEFORE removing
        saved_sessions = []
        for sid, session in webrtc_sessions.items():
            if session.get("app_ws") == websocket:
                saved_sessions.append((sid, session.get("device_id")))

        # Same-id resume: a newer socket now holds this session. Hand our video
        # routing to it instead of tearing the live video down.
        successor = manager.get_session(user_id, device_id)
        if successor and successor["ws"] is not websocket and successor["session_id"] == session_id:
            kept = []
            for sid, dev_id in saved_sessions:
                if dev_id == device_id and sid in webrtc_sessions:
                    webrtc_sessions[sid]["app_ws"] = successor["ws"]
                    logger.info(f"[WEBRTC] Session {sid} handed to the resuming socket (device {dev_id})")
                else:
                    kept.append((sid, dev_id))
            saved_sessions = kept

        # Disconnect this websocket from the manager
        await manager.disconnect_app(websocket)

        # Check if user still has other active connections
        has_other_connections = (
            user_id in manager.app_connections
            and len(manager.app_connections[user_id]) > 0
        )

        if has_other_connections:
            # User still connected on another session — clean up this WS's sessions normally
            for sid, dev_id in saved_sessions:
                webrtc_sessions.pop(sid, None)
                if dev_id and manager.webrtc_sessions.get(dev_id) == sid:
                    logger.info(f"[WEBRTC] Closing session {sid} for device {dev_id} (app has other connections)")
                    await manager.close_webrtc_session(sid, dev_id, reason="relay:app-disconnected")
        elif user_id in manager.grace_timers:
            # Already in grace period (e.g., another WS just disconnected) — append sessions
            manager.grace_webrtc_sessions.setdefault(user_id, []).extend(saved_sessions)
            logger.info(f"[GRACE] Appended {len(saved_sessions)} session(s) to existing grace period for user {user_id}")
        else:
            # Last connection — start grace period
            manager.start_grace_period(user_id, saved_sessions)


@router.websocket("/ws")
async def websocket_generic_endpoint(
    websocket: WebSocket,
    settings: Settings = Depends(get_settings),
    manager: ConnectionManager = Depends(get_connection_manager)
):
    """
    Generic WebSocket endpoint that handles authentication via message.
    Supports both robot and app connections with in-band auth.
    """
    await websocket.accept()

    authenticated = False
    connection_type = None
    identifier = None  # device_id for robot, user_id for app
    client_ip = get_client_ip(websocket)

    try:
        # Wait for auth message
        data = await websocket.receive_text()

        try:
            message = json.loads(data)
        except json.JSONDecodeError:
            await websocket.send_json({
                "type": "auth_result",
                "success": False,
                "message": "Invalid JSON"
            })
            await websocket.close(code=4000)
            return

        if message.get("type") != "auth":
            await websocket.send_json({
                "type": "auth_result",
                "success": False,
                "message": "First message must be auth"
            })
            await websocket.close(code=4000)
            return

        token = message.get("token")
        device_id = message.get("device_id")

        # Determine if this is a robot or app connection
        if device_id:
            # Robot connection - token is HMAC signature
            device_secret = db_get_device_secret(device_id) or settings.device_secret
            if not verify_device_signature(device_id, token, device_secret):
                await websocket.send_json({
                    "type": "auth_result",
                    "success": False,
                    "message": "Invalid device signature"
                })
                await websocket.close(code=WS_CLOSE_AUTH_FAILED)
                return

            connection_type = "robot"
            identifier = device_id

            # Get owner from database (authoritative source)
            owner_id = db_get_device_owner(device_id)
            if owner_id:
                logger.info(f"Device {device_id} paired to user {owner_id} (from DB)")
            else:
                logger.warning(f"Device {device_id} has no owner in database")
            from app.services import pairing
            pairing.device_dog_ids(device_id)  # never block a robot: owner gets a placeholder dog if none

            # Register in manager (but don't call accept() again)
            if device_id in manager.robot_connections:
                old_ws = manager.robot_connections[device_id]
                await manager.disconnect_robot(old_ws)

            manager.robot_connections[device_id] = websocket
            manager.connection_metadata[websocket] = {
                "type": "robot",
                "device_id": device_id,
                "connected_at": datetime.now(timezone.utc),
                "ip": client_ip,
            }
            if owner_id:
                manager.device_owners[device_id] = owner_id

            logger.info(f"Robot {device_id} connected from {client_ip} (generic endpoint)")
            update_device_online_status(device_id, True)
            from app.services import robot_state
            robot_state.on_robot_connected(device_id)

        else:
            # App connection - token is JWT
            payload = decode_token(token, settings)
            if not payload:
                await websocket.send_json({
                    "type": "auth_result",
                    "success": False,
                    "message": "Invalid or expired token"
                })
                await websocket.close(code=WS_CLOSE_AUTH_FAILED)
                return

            user_id = payload.get("sub")
            if not user_id:
                await websocket.send_json({
                    "type": "auth_result",
                    "success": False,
                    "message": "Invalid token payload"
                })
                await websocket.close(code=WS_CLOSE_AUTH_FAILED)
                return

            connection_type = "app"
            identifier = user_id

            # Register in manager
            if user_id not in manager.app_connections:
                manager.app_connections[user_id] = []
            manager.app_connections[user_id].append(websocket)
            manager.connection_metadata[websocket] = {
                "type": "app",
                "user_id": user_id,
                "connected_at": datetime.now(timezone.utc),
                "ip": client_ip,
            }
            logger.info(f"App session connected for user {user_id} from {client_ip} (generic endpoint)")

        authenticated = True
        await websocket.send_json({
            "type": "auth_result",
            "success": True
        })

        # Send initial data for app connections
        if connection_type == "app":
            # Check for grace period reconnection
            restored_sessions = manager.cancel_grace_period(identifier)
            if restored_sessions:
                for session_id, dev_id in restored_sessions:
                    if session_id in webrtc_sessions:
                        webrtc_sessions[session_id]["app_ws"] = websocket
                        logger.info(f"[GRACE] Restored WebRTC session {session_id} for device {dev_id}")
                        await websocket.send_json({
                            "type": "session_restored",
                            "session_id": session_id,
                            "device_id": dev_id,
                        })
                logger.info(f"[GRACE] User {identifier} reconnected, restored {len(restored_sessions)} session(s)")

            # Send current status of user's paired devices and notify robots that user is online
            user_devices = manager.get_user_devices(identifier)
            for device_id in user_devices:
                await websocket.send_json({
                    "type": "robot_status",
                    "device_id": device_id,
                    "online": manager.is_robot_online(device_id)
                })
                # Notify robot that user has connected (if robot is online)
                if manager.is_robot_online(device_id):
                    await manager.send_to_robot(device_id, {
                        "type": "user_connected",
                        "user_id": identifier
                    })
                    logger.info(f"[CONNECT] Sent user_connected to robot {device_id} for user {identifier} from {client_ip}")

            # Replay buffered events for all user devices (legacy path).
            # The legacy path carries no client watermark, so without the
            # server-side delivered watermark EVERY reconnect re-delivered the
            # entire buffer (up to 200 events) — the "same guardian alert every
            # minute" duplication. Now each event is replayed to a user at most
            # once per relay process lifetime.
            for device_id in user_devices:
                # Deliver retained network_state (local-mode contract 2026-07-27)
                await _send_retained_network_state(websocket, device_id)
                device_buf = replay_manager.get(device_id)
                if device_buf:
                    battery = device_buf.get_latest_battery()
                    if battery:
                        await websocket.send_json({
                            "type": "battery_snapshot",
                            "device_id": device_id,
                            **battery,
                        })
                    replay_from = replay_manager.delivered_watermark(identifier, device_id)
                    events = device_buf.replay_since(replay_from)
                    for entry in events:
                        payload = entry["payload"]
                        await websocket.send_json({
                            **payload,
                            "id": payload.get("event_id"),
                            "seq": entry["seq"],
                            "ts_server": entry["ts_server"],
                            "buffered": True,
                        })
                    if events:
                        replay_manager.advance_delivered(identifier, device_id, max(e["seq"] for e in events))
                        logger.info(
                            f"[REPLAY] Sent {len(events)} buffered events to user {identifier} "
                            f"for device {device_id} (legacy, replay_from={replay_from})"
                        )

            # ROBOT-STATE v2 (E2): the state of every paired robot on client connect
            from app.services import robot_state
            await robot_state.send_all_to_app(websocket.send_json, manager.get_user_devices(identifier))

            # Send today's metrics for each of the user's dogs
            try:
                user_dogs_list = get_user_dogs(identifier)
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                for dog in user_dogs_list:
                    dog_metrics = db_get_metrics(dog["id"], identifier, today)
                    dog_metrics.pop("dog_id", None)
                    await websocket.send_json({
                        "type": "metrics_sync",
                        "dog_id": dog["id"],
                        "metrics": dog_metrics,
                    })
            except Exception as e:
                logger.error(f"[METRICS] Failed to send metrics_sync to user {identifier}: {e}")

        # Main message loop
        while True:
            data = await websocket.receive_text()

            # Track activity for grace period (app connections)
            if connection_type == "app":
                manager.update_activity(identifier)

            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                continue

            msg_type = message.get("type")

            # Buffer event for offline replay (legacy /ws robot path)
            if connection_type == "robot":
                if _is_retired_frame(message):
                    continue
                _normalize_robot_event(message)
                maybe_buffer_event(identifier, message)
                # Retain latest network_state for late-connecting app sessions
                _maybe_retain_network_state(identifier, message)

            # Log large payloads with connection health monitoring (P1: Build 34)
            msg_size = len(data)

            # Reject messages over 1MB from apps - use HTTP upload instead (Build 38)
            if connection_type == "app" and msg_size > MAX_WEBSOCKET_MESSAGE_SIZE:
                logger.warning(f"[REJECTED] Message too large from App({identifier}): {msg_size//1024}KB, type={msg_type or message.get('command')}")
                await websocket.send_json({
                    "type": "error",
                    "code": "MESSAGE_TOO_LARGE",
                    "message": f"Message too large ({msg_size//1024}KB). Use HTTP upload for files over 1MB. See POST /api/music/upload"
                })
                continue

            if msg_size > LARGE_MESSAGE_THRESHOLD:
                logger.warning(f"[LARGE-MSG] {connection_type}({identifier}): {msg_type or message.get('command')}, {msg_size//1024//1024}MB - may affect connection stability")
            elif msg_size > 10000:
                logger.info(f"[LARGE] {connection_type}({identifier}): {msg_type or message.get('command')}, ~{msg_size//1000}KB")

            # Handle ping/pong
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            # Handle WebRTC signaling
            if connection_type == "robot":
                if msg_type == "webrtc_offer":
                    await handle_webrtc_offer(message, identifier, manager)
                    continue
                if msg_type == "webrtc_ice":
                    await handle_webrtc_ice(message, "robot", identifier, manager)
                    continue
                if msg_type == "webrtc_close":
                    await handle_webrtc_close(message, manager)
                    continue

                # Handle status_update from robot
                if msg_type == "status_update":
                    if "device_id" not in message:
                        message["device_id"] = identifier
                    owner_id = manager.get_device_owner(identifier)
                    # Log mode field for passthrough verification
                    status_mode = message.get("mode") or message.get("data", {}).get("mode")
                    from app.services import robot_state
                    robot_state.on_status(identifier, _status_fields(message))
                    if status_mode:
                        logger.info(f"[STATUS] Robot({identifier}): mode={status_mode} battery={message.get('battery', message.get('data', {}).get('battery', '?'))}")
                    if owner_id:
                        await manager.send_to_user_apps(owner_id, message)
                        logger.info(f"[ROUTE] Robot({identifier}) -> App({owner_id}): status_update")
                    continue

                if msg_type in ("command_result", "photo_ready"):
                    await _handle_robot_command_result(identifier, message)
                    continue

                if msg_type == "photo_upload" and message.get("kind") == "frame_sample":   # Frame Feed v1 (F3)
                    from frame_feed.api import handle_photo_upload
                    await handle_photo_upload(identifier, manager.get_device_owner(identifier), message, websocket)
                    continue

                if msg_type == "photo_upload" and _identity_on():   # Dog Identity v1 (C4 / C7)
                    await _handle_photo_upload(identifier, message, websocket)
                    continue

                # Handle video_ready from robot (may contain large base64 payload)
                if msg_type == "video_ready":
                    if "device_id" not in message:
                        message["device_id"] = identifier

                    owner_id = manager.get_device_owner(identifier)
                    logger.info(f"RELAY: Forwarding video_ready ({msg_size} bytes) to app for device {identifier}")

                    maybe_store_event(identifier, owner_id, message)
                    if owner_id:
                        delivered = await manager.send_to_user_apps(owner_id, message)
                        if delivered > 0:
                            logger.info(f"[EVENT-OK] video_ready delivered to {delivered} app(s)")
                        else:
                            logger.warning(f"[EVENT-FAIL] video_ready NOT delivered - no apps connected")
                    else:
                        logger.warning(f"[ROUTE] Robot({identifier}) -> ???: video_ready (no owner)")
                    continue

                # Handle upload result events from robot (Build 34 Task 2)
                if msg_type in ("upload_complete", "upload_error", "upload_result"):
                    if "device_id" not in message:
                        message["device_id"] = identifier
                    if "timestamp" not in message:
                        message["timestamp"] = datetime.now(timezone.utc).isoformat()

                    owner_id = manager.get_device_owner(identifier)
                    filename = message.get("filename", "unknown")
                    success = message.get("success", False)
                    error = message.get("error")

                    if success:
                        logger.info(f"[UPLOAD] Success from {identifier}: {filename}")
                    else:
                        logger.warning(f"[UPLOAD] Failed from {identifier}: {filename} - {error}")

                    maybe_store_event(identifier, owner_id, message)
                    if owner_id:
                        delivered = await manager.send_to_user_apps(owner_id, message)
                        if delivered > 0:
                            logger.info(f"[EVENT-OK] {msg_type} delivered to {delivered} app(s)")
                        else:
                            logger.warning(f"[EVENT-FAIL] {msg_type} NOT delivered - no apps connected")
                    continue

                # Handle audio_state events from robot (Build 34 Task 3)
                if msg_type == "audio_state":
                    if "device_id" not in message:
                        message["device_id"] = identifier

                    owner_id = manager.get_device_owner(identifier)
                    state = message.get("state", "unknown")
                    logger.info(f"[AUDIO] State from {identifier}: {state}")

                    maybe_store_event(identifier, owner_id, message)
                    if owner_id:
                        delivered = await manager.send_to_user_apps(owner_id, message)
                        if delivered > 0:
                            logger.info(f"[EVENT-OK] audio_state delivered to {delivered} app(s)")
                        else:
                            logger.warning(f"[EVENT-FAIL] audio_state NOT delivered")
                    continue

                # Handle schedule events from robot (Build 41 - Schedule Event Verification)
                if msg_type in ("schedule_created", "schedule_updated", "schedule_deleted"):
                    if "device_id" not in message:
                        message["device_id"] = identifier
                    if "timestamp" not in message:
                        message["timestamp"] = datetime.now(timezone.utc).isoformat()

                    owner_id = manager.get_device_owner(identifier)
                    schedule_id = message.get("schedule_id", message.get("data", {}).get("schedule_id", "unknown"))

                    logger.info(f"[SCHEDULE] {msg_type} from {identifier}: schedule_id={schedule_id}")

                    maybe_store_event(identifier, owner_id, message)
                    if msg_type == "schedule_deleted":
                        await _sync_robot_schedule_delete(message, identifier, owner_id)
                    if owner_id:
                        delivered = await manager.send_to_user_apps(owner_id, message)
                        if delivered > 0:
                            logger.info(f"[SCHEDULE-OK] {msg_type} delivered to {delivered} app(s)")
                        else:
                            logger.warning(f"[SCHEDULE-FAIL] {msg_type} NOT delivered - no apps connected")
                    else:
                        logger.warning(f"[SCHEDULE] {msg_type} from {identifier} - no owner found")
                    continue

                # Forward events to owner's apps (legacy "event" field format)
                if "event" in message:
                    if "timestamp" not in message:
                        message["timestamp"] = datetime.now(timezone.utc).isoformat()
                    if "device_id" not in message:
                        message["device_id"] = identifier

                    event_name = message.get("event")
                    owner_id = manager.get_device_owner(identifier)

                    # Enhanced logging for mission events
                    if event_name == "mission_progress":
                        data = message.get("data", {})
                        logger.info(f"[MISSION] Progress event from {identifier}: status={data.get('status')} "
                                    f"stage={data.get('stage')}/{data.get('total_stages')} "
                                    f"mission_type={data.get('mission_type')}")
                        # Build 40: Warn if mission data is empty (diagnostic for debugging)
                        if not data.get("status") and not data.get("action"):
                            logger.warning(
                                f"[MISSION] Empty progress data from {identifier} — "
                                f"fields: status={data.get('status')}, action={data.get('action')}, "
                                f"stage={data.get('stage_number')}/{data.get('total_stages')}"
                            )
                    elif event_name in ("bark_detected", "dog_detected", "treat_dispensed"):
                        logger.info(f"[EVENT] {event_name} from {identifier}: {message.get('data', {})}")
                    if event_name == "treat_dispensed":
                        get_treat_watchdog().treat_dispensed(identifier)

                    # Store event for offline retrieval
                    maybe_store_event(identifier, owner_id, message)

                    # Auto-persist SG events to activity_events for REST timeline
                    _maybe_persist_as_activity(identifier, owner_id, message)

                    # App deleted a relay-made schedule on the robot: drop it from the relay's missions too
                    if event_name == "schedule_deleted":
                        await _sync_robot_schedule_delete(message, identifier, owner_id)

                    # Forward event and verify delivery (P2: Build 34 - Event Forwarding Verification)
                    delivered_count = await manager.forward_event_to_owner(identifier, message)
                    if event_name in TRACKED_EVENTS:
                        if delivered_count > 0:
                            logger.info(f"[EVENT-OK] {event_name} delivered to {delivered_count} app(s) for user {owner_id}")
                        else:
                            logger.warning(f"[EVENT-FAIL] {event_name} NOT delivered - user {owner_id} has no connected apps")
                    else:
                        logger.info(f"[ROUTE] Robot({identifier}) -> App({owner_id}): event={event_name}")
                    continue

                # Handle metric_event from robot
                if msg_type == "metric_event":
                    owner_id = manager.get_device_owner(identifier)
                    if owner_id:
                        dog_id = message.get("dog_id")
                        metric_type = message.get("metric_type")
                        value = message.get("value", 1)
                        mission_type = message.get("mission_type")
                        mission_result = message.get("mission_result")
                        details = message.get("details")

                        # Metric writes are increments (non-idempotent) — a replayed
                        # event must never double-count. Still forwarded to apps.
                        if _is_replayed_duplicate(message):
                            logger.info(f"[DEDUP] Replayed metric_event from {identifier} "
                                        f"(event_id={message.get('event_id')}) — skipping persist")
                        elif dog_id and mission_type and mission_result:
                            db_log_mission(dog_id, owner_id, mission_type, mission_result, details)
                        elif dog_id and metric_type:
                            try:
                                db_log_metric(dog_id, owner_id, metric_type, value)
                            except ValueError as e:
                                logger.warning(f"[METRICS] Invalid metric from robot {identifier}: {e}")
                                continue

                        message["device_id"] = identifier
                        await manager.send_to_user_apps(owner_id, message)
                        logger.info(f"[ROUTE] Robot({identifier}) -> App({owner_id}): metric_event")
                    continue

                # Catch-all: forward any other type-based message to owner's apps
                if msg_type:
                    if "device_id" not in message:
                        message["device_id"] = identifier
                    owner_id = manager.get_device_owner(identifier)
                    maybe_store_event(identifier, owner_id, message)
                    if owner_id:
                        await manager.send_to_user_apps(owner_id, message)
                        logger.info(f"[ROUTE] Robot({identifier}) -> App({owner_id}): {msg_type}")
                    else:
                        logger.warning(f"[ROUTE] Robot({identifier}) -> ???: {msg_type} (no owner)")

            elif connection_type == "app":
                # Handle debug_log from app - log to server, don't forward
                if msg_type == "debug_log":
                    tag = message.get("tag", "APP")
                    msg = message.get("message", "")
                    logger.info(f"[APP-DEBUG][{tag}] {msg}")
                    continue

                # Handle get_status request
                if msg_type == "get_status":
                    # Use a local name — do NOT clobber the connection-scoped device_id.
                    status_device_id = message.get("device_id")
                    if status_device_id:
                        device_paired = manager.get_device_owner(status_device_id) == identifier
                        robot_online = manager.is_robot_online(status_device_id)
                        await websocket.send_json({
                            "type": "status_response",
                            "device_id": status_device_id,
                            "device_paired": device_paired,
                            "robot_online": robot_online,
                            "asleep": device_paired and sleep_wake.is_asleep(status_device_id),
                        })
                        logger.info(f"[ROUTE] App({identifier}) get_status: device={status_device_id}, paired={device_paired}, online={robot_online}")
                    continue

                if msg_type == "webrtc_request":
                    await handle_webrtc_request(websocket, message, identifier, manager)
                    continue
                if msg_type == "webrtc_answer":
                    await handle_webrtc_answer(message, identifier, manager)
                    continue
                if msg_type == "webrtc_ice":
                    await handle_webrtc_ice(message, "app", identifier, manager)
                    continue
                if msg_type == "webrtc_close":
                    await handle_webrtc_close(message, manager)
                    continue

                # Forward commands to robot
                if "command" in message:
                    cmd_type = message.get("command")
                    is_drive_cmd = cmd_type in DRIVE_COMMANDS

                    # Rate limit check — skip for drive commands (stale check handles flooding)
                    if not is_drive_cmd:
                        rate_limit_reason = manager.check_rate_limit(identifier, cmd_type, ip=client_ip)
                        if rate_limit_reason:
                            await websocket.send_json({
                                "type": "error",
                                "code": "RATE_LIMITED",
                                "message": rate_limit_reason
                            })
                            continue

                    # Skip stale check for upload commands (large files take time to prepare)
                    is_upload_cmd = cmd_type in ("upload_song", "audio_upload", "upload_audio", "upload_file")
                    if is_upload_cmd:
                        filename = message.get("filename", message.get("data", {}).get("filename", "unknown"))
                        logger.info(f"[UPLOAD] Received {cmd_type} from App({identifier}): {filename}, size={msg_size//1024}KB")

                    # Check for stale commands (older than 2 seconds) - skip for uploads
                    if not is_upload_cmd:
                        stale, age_ms = is_stale_command(message)
                        if stale:
                            if not is_drive_cmd:
                                logger.warning(f"[STALE] Dropping stale command from App({identifier}): {cmd_type} (age={age_ms}ms)")
                            await websocket.send_json({
                                "type": "error",
                                "code": "STALE_COMMAND",
                                "message": f"Command too old ({age_ms}ms), dropped"
                            })
                            continue

                    # Get target device - check "device_id" first, then "target_device"
                    target_device = message.get("device_id") or message.get("target_device")
                    message.pop("device_id", None)
                    message.pop("target_device", None)

                    if not target_device:
                        user_devices = manager.get_user_devices(identifier)
                        if user_devices:
                            target_device = user_devices[0]
                            if not is_drive_cmd:
                                logger.info(f"[ROUTE] No device specified, defaulting to: {target_device}")

                    if target_device:
                        handled, on_sent, on_fail = await _app_command_preflight(websocket, identifier, target_device, message)
                        if handled:
                            continue
                        success = await manager.forward_command_to_robot(identifier, target_device, message, ip=client_ip,
                                                                         on_sent=on_sent, on_fail=on_fail)
                        if success:
                            if is_drive_cmd:
                                logger.debug(f"[ROUTE] App({identifier}) -> Robot({target_device}): {cmd_type}")
                            else:
                                logger.info(f"[ROUTE] App({identifier}) -> Robot({target_device}): {cmd_type}")
                            # Build 41: Enhanced logging for mission commands
                            if cmd_type == "start_mission":
                                mission_type = message.get("mission_type", message.get("data", {}).get("mission_type", "unknown"))
                                logger.info(f"[MISSION-CMD] start_mission sent to {target_device}: mission_type={mission_type}")
                            # Build 43: Enhanced logging for set_mode commands (mode-switching diagnostics)
                            if cmd_type == "set_mode":
                                mode_data = message.get("data", {})
                                logger.info(
                                    f"[SET_MODE] user={identifier} device={target_device} "
                                    f"mode={mode_data.get('mode')} source={mode_data.get('source')} "
                                    f"app_ts={mode_data.get('timestamp')} "
                                    f"relay_ts={datetime.now(timezone.utc).isoformat()} ip={client_ip}"
                                )
                            # Build 48: treat_counter_set routing verification
                            if cmd_type == "treat_counter_set":
                                logger.info(f"RELAY: Routing treat_counter_set to device {target_device}")
                            # 2026-11-09: the app's Settings treat limit rides in mission_config {daily_limit_enabled,
                            # daily_limit}; mirror the final value into treat_schedule (robot + AI assistants read it).
                            if cmd_type == "mission_config":
                                settings_service.sync_app_daily_limit(identifier, message)
                            # Tell the app if the robot never confirms the treat (silent robot-side refusal)
                            if cmd_type == "dispense_treat":
                                get_treat_watchdog().app_treat_sent(identifier, target_device, message, manager.send_to_user_apps)
                        else:
                            logger.warning(f"[ROUTE] App({identifier}) -> Robot({target_device}): {cmd_type} FAILED")
                    else:
                        logger.warning(f"[ROUTE] App({identifier}) -> ???: {cmd_type} (no device)")

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected: {connection_type} {identifier}")
    except Exception as e:
        logger.error(f"Error in websocket: {e}")
    finally:
        if authenticated:
            if connection_type == "robot":
                cleanup_sessions_for_device(identifier, manager)
                await manager.disconnect_robot(websocket)
                update_device_online_status(identifier, False)
                from app.services import robot_state
                robot_state.on_robot_disconnected(identifier)
            elif connection_type == "app":
                # Collect WebRTC session data for this websocket BEFORE removing
                saved_sessions = []
                for session_id, session in webrtc_sessions.items():
                    if session.get("app_ws") == websocket:
                        saved_sessions.append((session_id, session.get("device_id")))

                # Disconnect this websocket from the manager
                await manager.disconnect_app(websocket)

                # Check if user still has other active connections
                has_other_connections = (
                    identifier in manager.app_connections
                    and len(manager.app_connections[identifier]) > 0
                )

                if has_other_connections:
                    for session_id, device_id in saved_sessions:
                        webrtc_sessions.pop(session_id, None)
                        if device_id and manager.webrtc_sessions.get(device_id) == session_id:
                            del manager.webrtc_sessions[device_id]
                            logger.info(f"[WEBRTC] Removed session {session_id} for device {device_id} (app has other connections)")
                elif identifier in manager.grace_timers:
                    manager.grace_webrtc_sessions.setdefault(identifier, []).extend(saved_sessions)
                    logger.info(f"[GRACE] Appended {len(saved_sessions)} session(s) to existing grace period for user {identifier}")
                else:
                    manager.start_grace_period(identifier, saved_sessions)
