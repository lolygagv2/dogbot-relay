"""Frame Feed app endpoints (F8), the photo_upload ack (F3) and the app status mirror (F5)."""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth import Actor, resolve_actor
from app.database import get_user_paired_devices
from app.services import robot_control, robot_state
from app.services.dog_identity import refusal
from frame_feed import contract as c, store

logger = logging.getLogger("frame_feed")
router = APIRouter(prefix="/api/frame-feed", tags=["Frame Feed v1"])


# ---------------------------------------------------------------- robot upload


async def handle_photo_upload(device_id: str, owner: Optional[str], message: dict, websocket) -> None:
    try:
        res = await asyncio.get_running_loop().run_in_executor(None, store.handle_upload, device_id, owner, message)
    except Exception as e:   # never break the robot loop over a sample
        logger.error(f"[FRAME-FEED] upload from {device_id} failed: {type(e).__name__}: {e}")
        res = {"ok": False, "error": "internal_error"}
    if not res["ok"]:
        logger.warning(f"[FRAME-FEED] {device_id}: sample {message.get('sample_id')} rejected: {res['error']}")
    ack = {"type": "photo_upload_ack", "kind": c.KIND, "sample_id": message.get("sample_id"), "ok": res["ok"],
           "photo_id": res.get("photo_id"), "duplicate": bool(res.get("duplicate"))}
    if res.get("error"):
        ack["error"] = res["error"]
    try:
        await websocket.send_json(ack)
    except Exception as e:  # pragma: no cover
        logger.debug(f"[FRAME-FEED] ack to {device_id} not sent: {e}")


# ---------------------------------------------------------------- app status


def status_fields(last_status: Optional[dict]) -> dict:
    """Nothing at all while FRAME_FEED_ENABLED is 0."""
    if not store.enabled():
        return {}
    data = (last_status or {}).get("data") or {}
    return {"frame_feed_available": "frame_feed_enabled" in data,
            **{k: data.get(k) for k in ("frame_feed_enabled", "frame_feed_saved_today", "frame_feed_sent_today")}}


# ---------------------------------------------------------------- app endpoints


def _guard(actor: Actor) -> None:
    if not store.enabled():
        raise refusal("feature_disabled", 403)
    if actor.kind not in ("app", "admin"):
        raise HTTPException(status_code=403, detail={"code": "app_only"})


def _robot(actor: Actor, requested: Any) -> str:
    """Like the treat button: the robot named by device_id, else one of the user's robots (an online
    one first). Offline -> robot_offline; nothing is queued."""
    from app.connection_manager import get_connection_manager
    manager = get_connection_manager()
    devices = get_user_paired_devices(actor.user_id)
    if requested:
        if requested not in devices:
            raise HTTPException(status_code=404, detail={"code": "device_not_paired"})
        devices = [requested]
    online = next((d for d in devices if manager.is_robot_online(d)), None)
    if not online:
        raise refusal(robot_state.ERR_OFFLINE)
    return online


async def _send(actor: Actor, device_id: str, command: str, data: dict, wait_s: Optional[float]) -> dict:
    """The robot's reply, or its refusal passed through."""
    from app.routers.dog_identity import _robot_reply
    source = robot_state.source_for(actor.kind)
    message = {"type": "command", "command": command, "data": {**data, "source": source},
               "command_id": str(uuid.uuid4()), "source": actor.label,
               "timestamp": datetime.now(timezone.utc).isoformat()}
    try:
        return _robot_reply(await robot_control._deliver(message, {}, device_id, None, actor, wait_s))
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {}
        if detail.get("refused"):
            raise
        raise refusal(str(detail.get("code") or "robot_refused"), e.status_code) from e


@router.post("/enabled")
async def post_enabled(body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    _guard(actor)
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(status_code=422, detail={"code": "invalid_value", "field": "enabled"})
    device = _robot(actor, body.get("device_id"))
    return await _send(actor, device, "set_frame_feed", {"enabled": body["enabled"]}, None)


@router.post("/tag-burst")
async def post_tag_burst(body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    _guard(actor)
    text = body.get("tag_text")
    text = text.strip() if isinstance(text, str) else ""
    if not 1 <= len(text) <= c.FF_TAG_TEXT_MAX_CHARS:
        raise refusal("invalid_tag_text", 422)
    device = _robot(actor, body.get("device_id"))
    return await _send(actor, device, "tag_burst", {"tag_text": text}, c.FF_TAG_REPLY_TIMEOUT_S)
