"""Dog Identity v1 routes (contract 1.0, 2026-12-01). Every route answers feature_disabled while
DOG_IDENTITY_ENABLED is 0. Guards live here, so the app and the MCP connector share them.

App (C15):
  GET    /api/dogs/{dog_id}/identity                               identity object
  PUT    /api/dogs/{dog_id}/identity/marks                         {"marks_owner"}
  POST   /api/dogs/{dog_id}/identity/references                    multipart `file` (JPEG)
  POST   /api/dogs/{dog_id}/identity/references/{ref_id}/confirm
  DELETE /api/dogs/{dog_id}/identity/references/{ref_id}
  GET    /api/events/{event_id}/evidence                           evidence object
  POST   /api/events/{event_id}/attribution                        owner row (connector: assistant row)
  POST   /api/override/clear                                       clear_dog_override, cleared_by owner_app
Connector (MCP process, internal token):
  PUT    /api/dogs/{dog_id}/identity/marks_assistant               {"text"}
  POST   /api/dogs/{dog_id}/identity/references/from_photo         {"photo_id"}
  GET    /api/identity/unreviewed_treats?since&limit
  POST   /api/dogs/{dog_id}/override                               {"minutes", "reason"}
  POST   /api/dogs/{dog_id}/override/clear
  POST   /api/dogs/{dog_id}/scan
  POST   /api/dogs/{dog_id}/look_at                                {"pan_deg", "tilt_deg"}
  POST   /api/dogs/{dog_id}/name_call
Images:
  GET    /api/photos/{photo_id}.jpg                                ?edge=768 (unguessable id, like media download)
"""
from __future__ import annotations

import copy
import logging
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response

from app.auth import Actor, check_dog_access, resolve_actor
from app.database import get_dog_by_id, get_dog_owner, get_user_paired_devices
from app.services import dog_identity as di
from app.services import robot_control, robot_state

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Dog identity"])

MAX_UPLOAD_BYTES = 15 * 1024 * 1024


def _app(actor: Actor) -> None:
    if actor.kind not in ("app", "admin"):
        raise HTTPException(status_code=403, detail={"code": "app_only"})


def _connector(actor: Actor) -> None:
    if actor.kind != "connector":
        raise HTTPException(status_code=403, detail={"code": "connector_only"})


def _app_or_connector(actor: Actor) -> None:
    if actor.kind not in ("app", "admin", "connector"):
        raise HTTPException(status_code=403, detail={"code": "not_allowed"})


def _event(actor: Actor, event_id: str) -> dict:
    ev = di.event_for_user(event_id, actor.user_id or "") if actor.kind != "admin" else di._event_row(event_id)
    if not ev:
        raise HTTPException(status_code=404, detail={"code": "event_not_found"})
    return ev


# ---------------------------------------------------------------- identity card (C15 1-5, L2)

@router.get("/api/dogs/{dog_id}/identity")
async def get_identity(dog_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app_or_connector(actor)
    check_dog_access(actor, dog_id)
    return di.identity_object(dog_id)


@router.put("/api/dogs/{dog_id}/identity/marks")
async def put_marks(dog_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app(actor)
    check_dog_access(actor, dog_id, write=True)
    di.set_marks(dog_id, "marks_owner", body.get("marks_owner"))
    return di.identity_object(dog_id)


@router.put("/api/dogs/{dog_id}/identity/marks_assistant")
async def put_marks_assistant(dog_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    prev, new = di.set_marks(dog_id, "marks_assistant", body.get("text"))
    return {"dog_id": dog_id, "marks_assistant": new, "previous_marks_assistant": prev}


@router.post("/api/dogs/{dog_id}/identity/references")
async def post_reference(dog_id: str, file: UploadFile = File(...), actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app(actor)
    owner = check_dog_access(actor, dog_id, write=True)
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise di.refusal("bad_image", 422, max_bytes=MAX_UPLOAD_BYTES)
    return di.add_owner_reference(dog_id, raw, owner or actor.user_id)


@router.post("/api/dogs/{dog_id}/identity/references/from_photo")
async def post_reference_from_photo(dog_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    return di.add_assistant_reference(dog_id, body.get("photo_id"), actor.user_id or "",
                                      di.client_name_for(actor.label))


@router.post("/api/dogs/{dog_id}/identity/references/{ref_id}/confirm")
async def confirm_reference(dog_id: str, ref_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app(actor)
    check_dog_access(actor, dog_id, write=True)
    return di.confirm_reference(dog_id, ref_id)


@router.delete("/api/dogs/{dog_id}/identity/references/{ref_id}")
async def delete_reference(dog_id: str, ref_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app(actor)   # only the owner, in the app, removes a reference photo
    check_dog_access(actor, dog_id, write=True)
    return di.delete_reference(dog_id, ref_id)


# ---------------------------------------------------------------- evidence + attribution (C15 6-7, L3)

@router.get("/api/events/{event_id}/evidence")
async def get_evidence(event_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app_or_connector(actor)
    ev = _event(actor, event_id)
    if ev["type"] != "treat":
        raise di.refusal("not_a_treat_event", 422)
    out = di.evidence_object(ev, with_detections=actor.kind == "connector")
    if actor.kind == "connector":
        d = ev.get("data") or {}
        out.update({"ts": ev["ts"], "id_method": d.get("id_method"), "reason": d.get("reason")})
    return out


@router.post("/api/events/{event_id}/attribution")
async def post_attribution(event_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _app_or_connector(actor)
    _event(actor, event_id)
    if actor.kind == "connector":
        return di.write_attribution(event_id=event_id, user_id=actor.user_id or "", outcome=body.get("outcome"),
                                    eaten_by_dog_id=body.get("eaten_by_dog_id"), confidence=body.get("confidence"),
                                    source="assistant", client_name=di.client_name_for(actor.label),
                                    client_id=actor.id, photo_index=body.get("photo_index"), note=body.get("note"))
    return di.write_attribution(event_id=event_id, user_id=actor.user_id or "", outcome=body.get("outcome"),
                                eaten_by_dog_id=body.get("eaten_by_dog_id"), confidence=1.0, source="owner")


@router.get("/api/identity/unreviewed_treats")
async def get_unreviewed(since: Optional[str] = None, limit: int = Query(default=20, ge=1, le=50),
                         actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _connector(actor)
    return di.unreviewed_treats(actor.user_id or "", since, limit)


# ---------------------------------------------------------------- photos

@router.get("/api/photos/{photo_name}")
async def get_photo_file(photo_name: str, edge: Optional[int] = Query(default=None, ge=64, le=2048)):
    """A photo by its id (`<photo_id>.jpg`). Like /api/media/download: no sign-in, the id is unguessable."""
    if not di.enabled():
        raise HTTPException(status_code=404, detail={"code": "feature_disabled"})
    photo_id = photo_name[:-4] if photo_name.endswith(".jpg") else photo_name
    try:
        uuid.UUID(photo_id)
    except ValueError:
        raise HTTPException(status_code=404, detail={"code": "no_such_photo"})
    p = di.get_photo(photo_id)
    if not p:
        raise HTTPException(status_code=404, detail={"code": "no_such_photo"})
    raw = di.photo_bytes(p, edge)
    if raw is None:
        raise HTTPException(status_code=410, detail={"code": "photo_expired"})
    return Response(content=raw, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


# ---------------------------------------------------------------- override (C3, C15 8, L4)

def _robot_reply(res: dict) -> dict:
    """The robot's command_result inner reply, or its refusal passed through unchanged."""
    if res.get("timed_out"):
        raise robot_control.refusal(robot_state.ERR_TIMEOUT)
    r = res.get("result") or {}
    if r.get("success") is not True:
        err = r.get("error")
        code = err.get("code") if isinstance(err, dict) else err
        # L4 (2026-12-26): the robot's message rides along as detail (e.g. why a scan failed)
        msg = err.get("message") if isinstance(err, dict) else None
        extra = {"detail": str(msg)[:200]} if msg else {}
        raise di.refusal(str(code or "robot_refused")[:64], 409, **extra)
    return r.get("result") if isinstance(r.get("result"), dict) else {}


def _online_robots(owner: Optional[str]) -> list[str]:
    from app.connection_manager import get_connection_manager
    m = get_connection_manager()
    return [d for d in (get_user_paired_devices(owner) if owner else []) if m.is_robot_online(d)]


async def _send_to_owner_robots(dog_id: str, command: str, data: dict, actor: Actor) -> list[tuple[str, dict]]:
    """Send one command to every online robot of the dog's owner (the robots a dog selection goes to).
    Nothing is stored or queued: no robot online -> robot_offline."""
    devices = _online_robots(get_dog_owner(dog_id))
    if not devices:
        raise di.refusal(robot_state.ERR_OFFLINE, 409)
    base, guard = robot_control.build_robot_message(command, data, actor, dog_id)
    out = []
    for d in devices:
        msg = copy.deepcopy(base)
        msg["command_id"] = str(uuid.uuid4())
        try:
            res = await robot_control._deliver(msg, guard, d, dog_id, actor, None)
        except HTTPException as e:
            code = e.detail.get("code") if isinstance(e.detail, dict) else None
            if code == robot_state.ERR_OFFLINE and len(devices) > 1:
                continue
            raise
        out.append((d, res))
    if not out:
        raise di.refusal(robot_state.ERR_OFFLINE, 409)
    return out


@router.post("/api/dogs/{dog_id}/override")
async def set_override(dog_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    """set_dog_override for dog_id on every online robot of the owner. Robot refusals pass through."""
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    minutes = body.get("minutes", di.OVERRIDE_DEFAULT_MINUTES)
    results = await _send_to_owner_robots(dog_id, "set_dog_override",
                                          {"dog_id": dog_id, "minutes": minutes, "reason": body.get("reason")}, actor)
    replies = []
    for device, res in results:
        reply = _robot_reply(res)
        fields = {k: reply.get(k) for k in ("override_id", "override_dog_id", "override_expires_at",
                                            "active_dog_id", "active_dog_source")}
        di.remember_override(device, {**fields, "override_set_by": f"assistant:{di.client_name_for(actor.label)}",
                                      "override_reason": str(body.get("reason") or "").strip()})
        replies.append({"device_id": device, **fields})
    first = replies[0]
    await _override_alert(dog_id, actor, first.get("override_expires_at"), str(body.get("reason") or "").strip())
    return {"ok": True, **{k: v for k, v in first.items() if k != "device_id"}, "robots": replies}


async def _override_alert(dog_id: str, actor: Actor, expires_at: Optional[str], reason: str) -> None:
    """Phone alert, exactly: {client name} switched the active dog to {dog name} until {h:mm a}. Reason: {reason}"""
    from datetime import datetime
    from app.services import push_service, settings_service
    owner = get_dog_owner(dog_id)
    if not owner:
        return
    when = "?"
    try:
        dt = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).astimezone(settings_service.get_timezone(dog_id))
        when = dt.strftime("%I:%M %p").lstrip("0")
    except (TypeError, ValueError):
        pass
    name = (get_dog_by_id(dog_id) or {}).get("name") or "your dog"
    body = f"{di.client_name_for(actor.label)} switched the active dog to {name} until {when}. Reason: {reason}"
    try:
        await push_service.send_push(user_id=owner, app_type="alert", title="Active dog switched", body=body,
                                     data={"type": "alert", "dog_id": dog_id, "kind": "dog_override_set",
                                           "actor": actor.label})
    except Exception as e:  # pragma: no cover
        logger.warning(f"[IDENTITY] override alert failed: {e}")


async def _clear(dog_id: str, actor: Actor) -> dict:
    results = await _send_to_owner_robots(dog_id, "clear_dog_override", {}, actor)
    cleared = False
    for device, res in results:
        cleared = bool(_robot_reply(res).get("cleared")) or cleared
    return {"cleared": cleared}


@router.post("/api/dogs/{dog_id}/override/clear")
async def clear_override_for_dog(dog_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    return await _clear(dog_id, actor)


@router.post("/api/override/clear")
async def clear_override_app(actor: Actor = Depends(resolve_actor)):
    """C15 row 8: the owner cancels the override from the app (cleared_by owner_app)."""
    di.require_enabled()
    _app(actor)
    from app.database import get_user_dogs
    dogs = [d.get("id") or d.get("dog_id") for d in get_user_dogs(actor.user_id or "") if d.get("role") == "owner"]
    if not dogs:
        raise HTTPException(status_code=404, detail={"code": "dog_not_found"})
    return await _clear(dogs[0], actor)


# ---------------------------------------------------------------- scan / name call (C7, C9, L5)

def _one_robot(dog_id: str) -> str:
    target, online = robot_control._pick_device(get_dog_owner(dog_id), None, dog_id)
    if not target or not online:
        raise di.refusal(robot_state.ERR_OFFLINE, 409)
    return target


@router.post("/api/dogs/{dog_id}/scan")
async def scan(dog_id: str, actor: Actor = Depends(resolve_actor)):
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    device = _one_robot(dog_id)
    di.check_scan_rate(device)
    res = await robot_control.dispatch(dog_id, "scan_for_dogs", {}, actor, device_id=device,
                                       wait_s=di.SCAN_REPLY_TIMEOUT_S)
    reply = _robot_reply(res)
    ids = di.scan_crop_photo_ids(str(reply.get("scan_id") or ""))
    for det in reply.get("detections") or []:
        if isinstance(det, dict):
            det["photo_id"] = ids.get(det.get("n")) if isinstance(det.get("n"), int) else None
    return {"ok": True, **reply}


@router.post("/api/dogs/{dog_id}/look_at")
async def look_at(dog_id: str, body: dict = Body(...), actor: Actor = Depends(resolve_actor)):
    """Absolute camera position (C8). Same guards, timeout and refusals as look."""
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    res = await robot_control.dispatch(dog_id, "look_at", {"pan_deg": body.get("pan_deg"), "tilt_deg": body.get("tilt_deg")},
                                       actor, wait_s=robot_control.LOOK_WAIT_S)
    reply = _robot_reply(res)
    return {"ok": True, **{k: reply.get(k) for k in ("pan", "tilt", "limit_reached")}, "command_id": res.get("command_id")}


@router.post("/api/dogs/{dog_id}/name_call")
async def name_call(dog_id: str, actor: Actor = Depends(resolve_actor)):
    """call_dog: the robot plays the owner's recording in slot name_call_<dog_id>, else the relay-made
    WIM-Z voice clip of the dog's name (fallback_url). Quiet hours as for speak; 3 per minute per robot."""
    from app.services import settings_service
    from app.voice_agent import tts
    di.require_enabled()
    _connector(actor)
    check_dog_access(actor, dog_id, write=True)
    if settings_service.in_quiet_hours(dog_id):
        raise HTTPException(status_code=403, detail={"code": "guard_denied", "guard": "speak_quiet_hours",
                                                     "reason": "the robot does not speak for assistants during quiet hours"})
    device = _one_robot(dog_id)
    di.check_name_call_rate(device)
    name = (get_dog_by_id(dog_id) or {}).get("name") or ""
    try:
        _clip, url = await tts.synthesize(name or "Hey", cache_key=f"name_call:{name}")
    except tts.TTSError as e:
        raise HTTPException(status_code=503, detail={"code": "speak_tts_failed", "reason": str(e)[:160]})
    res = await robot_control.dispatch(dog_id, "name_call", {"fallback_url": url}, actor, device_id=device, wait_s=8)
    reply = _robot_reply(res)
    return {"ok": True, "played": reply.get("played"), "voice": reply.get("voice")}
