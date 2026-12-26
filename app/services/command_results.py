"""Awaitable robot command results (amendment 2026-11-06, item 1).

The robot answers every relay command with
`{"type": "command_result", "command_id", "command", "success", "result", "error", "duration_ms"}`
over its WebSocket (ROBOT-STATE v2: the key is "success"; "ok" is not used in command_result).
`robot_control.dispatch` registers the command_id before sending; the WS handler calls
`resolve`; HTTP callers can wait (`wait_s`) or poll the stored result (kept 10 minutes).
In-process only (single relay worker).

Deferred results (2026-11-07): a robot that needs longer (e.g. a take_photo capture over 8 s)
may send an interim command_result with `result.deferred: true`; it is stored and forwarded but
does NOT wake waiters. The final result comes later as a normal command_result or as a
`photo_ready` frame {command_id, photo_id, image_url}, which the WS handler turns into one.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

RESULT_TTL_S = 600
_pending: dict[str, asyncio.Future] = {}
_results: dict[str, dict] = {}
_meta: dict[str, dict] = {}


def register(command_id: str, *, dog_id: Optional[str] = None, device_id: Optional[str] = None,
             command: Optional[str] = None, source: Optional[str] = None,
             reason: Optional[str] = None) -> None:
    _meta[command_id] = {"dog_id": dog_id, "device_id": device_id, "command": command, "source": source,
                         "reason": reason, "sent_at": time.time()}
    try:
        loop = asyncio.get_running_loop()
        if command_id not in _pending:
            _pending[command_id] = loop.create_future()
    except RuntimeError:  # pragma: no cover
        pass
    _gc()


def resolve(command_id: str, payload: dict) -> Optional[dict]:
    """Store a result and wake any waiter. Returns the meta (dog_id/device_id/command) if known."""
    result = {
        "command_id": command_id,
        "success": payload.get("success") is True,
        "result": payload.get("result"),
        "error": payload.get("error"),
        "duration_ms": payload.get("duration_ms"),
        "timestamp": payload.get("timestamp"),
        "received_at": time.time(),
    }
    meta = _meta.get(command_id) or {}
    result.update({k: meta.get(k) for k in ("dog_id", "device_id", "command")})
    result["interim"] = is_interim(payload)
    _results[command_id] = result
    if result["interim"]:
        return meta or None   # keep waiters waiting for the final result
    fut = _pending.pop(command_id, None)
    if fut and not fut.done():
        fut.set_result(result)
    return meta or None


# Commands the robot answers with command_ack instead of command_result (L5, 2026-12-26).
ACK_COMMANDS = {"audio_volume"}


def resolve_ack(device_id: str, message: dict) -> Optional[dict]:
    """A robot command_ack for a relay-sent ACK_COMMANDS command becomes its command_result.
    Matched by command_id; an ack without one resolves this robot's oldest pending command of the
    ack's command name. Returns the meta when one was resolved, else None (the ack was for the app)."""
    cid = message.get("command_id")
    meta = _meta.get(cid) if cid else None
    if meta is None and not cid:
        name = message.get("command")
        waiting = [(m["sent_at"], c) for c, m in _meta.items()
                   if m.get("device_id") == device_id and m.get("command") == name and c in _pending]
        if waiting:
            cid = min(waiting)[1]
            meta = _meta[cid]
    if meta is None or meta.get("command") not in ACK_COMMANDS or cid not in _pending:
        return None
    # robot ack (2026-12-26): {type, command, success, command_id (echoed), volume (the level in force
    # after the command, clamped 0-100; on failure the level kept)}; failure adds error: invalid_value,
    # not_applied, or the exception text
    err = message.get("error")
    ok = message.get("success", message.get("ok", True)) is not False and not err
    result = dict(message["result"]) if isinstance(message.get("result"), dict) else {}
    vol = message.get("volume")
    if isinstance(vol, (int, float)) and not isinstance(vol, bool):
        result["volume"] = vol
    if not ok and not err:
        err = "not_applied"
    return resolve(cid, {"success": ok, "result": result or None, "error": str(err)[:200] if err else None,
                         "timestamp": message.get("timestamp")})


def is_interim(payload: dict) -> bool:
    r = payload.get("result")
    return isinstance(r, dict) and r.get("deferred") is True


def from_photo_ready(message: dict) -> dict:
    """photo_ready {command_id, photo_id, image_url} -> the final command_result payload."""
    image_url = message.get("image_url")
    return {"type": "command_result", "command_id": message.get("command_id"), "command": "take_photo",
            "success": bool(image_url),
            "result": {"image_url": image_url, "photo_id": message.get("photo_id"), "deferred": False},
            "error": None if image_url else (message.get("error") or "no_image_url"),
            "timestamp": message.get("timestamp")}


async def wait(command_id: str, timeout_s: float) -> Optional[dict]:
    done = _results.get(command_id)
    if done and not done.get("interim"):
        return done
    fut = _pending.get(command_id)
    if fut is None:
        return None
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout_s)
    except asyncio.TimeoutError:
        return None


def get(command_id: str) -> Optional[dict]:
    return _results.get(command_id)


def _gc() -> None:
    cutoff = time.time() - RESULT_TTL_S
    for cid in [c for c, r in _results.items() if r.get("received_at", 0) < cutoff]:
        _results.pop(cid, None)
        _meta.pop(cid, None)
    for cid in [c for c, m in _meta.items() if m.get("sent_at", 0) < cutoff and c not in _results]:
        _meta.pop(cid, None)
        fut = _pending.pop(cid, None)
        if fut and not fut.done():
            fut.cancel()
