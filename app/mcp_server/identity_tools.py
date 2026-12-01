"""Dog Identity v1 MCP tools (contract 1.0 C10, relay task L6). Registered only while
DOG_IDENTITY_ENABLED=1; with the flag at 0 the tool list is exactly as before.

Writes go through the relay's HTTP routes (app/routers/dog_identity.py) so the guards are the same for
the app and the connector; images are read from the shared photo store. Image results: one text item
with the JSON, then for each image one text item with its label followed by the image item.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

from app.database import get_dog_by_id, get_user_dogs
from app.mcp_server.authz import audited
from app.services import dog_identity as di
from app.services.relay_client import RelayRefusal

DESCRIPTIONS = {
    "get_dog_identity": "How to tell the owner's dogs apart. For each dog: the owner's notes (marks_owner), your own earlier notes (marks_assistant) and up to 6 reference photos, returned as images after the JSON. Call this once before reviewing treat stills or searching for a dog. dog_ids: optional list of up to 4 dog_id values; required when the account has more than 4 dogs. Requires the photos permission.",
    "set_dog_marks": "Save your own short notes on how to tell this dog from the owner's other dogs (up to 500 characters), for example \"gold ears, slimmer and smaller than Bezik\". This replaces your earlier notes for this dog. The owner's own notes are separate and cannot be changed from here. Write only what is visible in photos. Requires the identity permission.",
    "save_reference_photo": "Keep a photo WIM-Z already holds (a photo_id from take_photo, scan_for_dogs or get_treat_evidence) as a reference photo of this dog. Only do this when the owner has told you which dog it is, or you matched it at confidence 0.80 or higher against owner-confirmed references. At most 6 per dog. The owner confirms or removes it in the app. Requires the identity permission.",
    "get_unreviewed_treats": "Treats from the last 7 days that have evidence stills and no record yet of who ate them, across all the owner's dogs, newest first. limit 1-50 (default 20). since: ISO-8601 timestamp. Returns event_id, ts, intended_for_dog_id (the dog the robot meant the treat for), intended_for_name, id_method, reason, source and photo_count for each, plus remaining.",
    "get_treat_evidence": "The stills WIM-Z took when a treat came out: up to 3, taken 0, 2 and 5 seconds after the treat was confirmed, returned as images after the JSON, with light_level, ir_mode and the dog boxes the robot saw in each. ir_mode true means a night image: do not rely on color. Requires the photos permission.",
    "set_treat_attribution": "Record what the evidence stills show for one treat. outcome: eaten (give eaten_by_dog_id), eaten_unknown_dog (a dog ate it but you cannot tell which, or it is not one of the owner's dogs), not_eaten, or cant_tell. confidence 0-1. photo_index 0-2: the still you relied on. note: up to 200 characters. Never guess between look-alike dogs: use eaten_unknown_dog or cant_tell. This does not change the robot's own record. It is stored beside it, and the owner can correct it in the app. Requires the identity permission.",
    "set_dog_override": "Tell the robot to treat dog_id as the active dog for the next minutes (5-720, default 60) instead of the dog selected in the app. Use it when the stills show a different dog is the one at the robot, or when the owner asks. reason (required, up to 120 characters) is shown to the owner in the app with a cancel button, and the owner gets a phone alert. It ends by itself. It also ends if the owner picks a different dog in the app or the robot restarts. A marker seen on camera and a command that names a dog still win. Nothing is queued: if the robot is offline this returns refused with reason robot_offline.",
    "clear_dog_override": "End the temporary active-dog override now. Returns cleared=false if there was none.",
    "scan_for_dogs": "Sweep the camera once across its full pan range (the robot body does not move) and return a cropped picture of each dog the robot saw, numbered left to right, with pan_deg, offset_deg, box_h_frac, conf and a photo_id. Takes about 10 seconds. Only crops of dogs are returned, never the room. To face dog n afterwards, call look_at with pan_deg + offset_deg. box_h_frac compares size only between dogs with the same frame_index. Works in idle and Silent Guardian; refused with mode_busy in Coach, Mission or Manual. At most one scan every 30 seconds. Requires the camera permission.",
    "look_at": "Turn the camera to an absolute position: pan_deg (+ is right) and tilt_deg (+ is up), 0,0 = centre. Values past the limits are clamped and limit_reached is true. The robot body does not move. gimbal_busy means the owner is steering it or the robot is moving: wait and try again.",
    "call_dog": "Call this dog by name through the robot's speaker, using the owner's own recorded call when there is one (voice: owner_recording), otherwise the WIM-Z voice (voice: wimz_voice). Refused during quiet hours. At most 3 per minute.",
}

# Sentences added to the changed tools' existing descriptions (C10 / L6), only while the flag is on.
ADDED_SENTENCE = {
    "take_photo": "The result includes a photo_id you can pass to save_reference_photo.",
    "get_events": "Treat events also carry intended_for_dog_id (the dog the robot meant the treat for), eaten_outcome, eaten_by_dog_id, eaten_confidence, eaten_source, effective_dog_id (the dog the treat counts for after review) and photo_count.",
    "get_event_photo": "For a treat, index 0, 1 or 2 picks the still taken 0, 2 or 5 seconds after the treat (default 1). To get all three at once use get_treat_evidence.",
    "get_robot_status": "Also returns the temporary active-dog override when one is set (override_dog_id, override_expires_at, override_set_by, override_reason), and active_dog_id with active_dog_source.",
    "get_day_summary": "treats counts the treats this dog is credited with after review, treats_intended the treats the robot meant for this dog, and treats_reviewed how many of them have a review.",
}

INSTRUCTIONS_PARAGRAPH = """Dog identity. To check who ate treats: call get_dog_identity once, then get_unreviewed_treats, then get_treat_evidence for each treat, compare the stills with the reference photos and notes, and record one set_treat_attribution per treat. Use cant_tell or eaten_unknown_dog whenever you are not sure; never guess between look-alike dogs. Night stills (ir_mode true) carry no reliable color. Size only compares between two dogs in the same still. If one dog other than the intended dog ate 3 treats in a row and the newest is under 30 minutes old, call set_dog_override for that dog for 60 minutes and tell the owner what you did and why. To find a dog: get_dog_identity, then scan_for_dogs, compare the crops with the references, look_at the best match (pan_deg + offset_deg), call_dog, wait 2 seconds, take_photo, and compare again. Say the dog is found only at confidence 0.80 or higher; otherwise show what you saw and say you cannot tell. Run at most 2 scans per search; between them you may turn the body once with move. After finding the dog, give a treat or set an override only if the owner asked for that. If the dog being looked for is not on the account, do not write identity notes or attributions for it; suggest the owner add the dog in the app."""


def described(name: str, doc: Optional[str]) -> Optional[str]:
    """The changed tools' description: unchanged with the flag off; plus the C10 sentence with it on."""
    if not di.enabled() or name not in ADDED_SENTENCE:
        return None   # the SDK uses the docstring, exactly as today
    import inspect
    return (inspect.cleandoc(doc or "") + " " + ADDED_SENTENCE[name]).strip()


def _jpeg(raw: bytes) -> Image:
    return Image(data=raw, format="jpeg")


def _refused(reason: str, **extra: Any) -> dict:
    return {"ok": False, "refused": True, "reason": reason, **extra}


def register_identity_tools(mcp: MCPServer, client_fn, check_dog_fn, control, read) -> None:
    """client_fn / check_dog_fn: tools.py's _client and _check_dog (scope check + owner from the token)."""

    @mcp.tool(name="get_dog_identity", description=DESCRIPTIONS["get_dog_identity"], annotations=read)
    @audited("get_dog_identity")
    async def get_dog_identity(dog_ids: Optional[list[str]] = None) -> list:
        _client, user_id = client_fn("get_dog_identity")
        if dog_ids is None:
            ids = [d.get("id") or d.get("dog_id") for d in get_user_dogs(user_id)]
            if len(ids) > 4:
                return [json.dumps(_refused("too_many_dogs", max=4))]
        else:
            if len(dog_ids) > 4:
                return [json.dumps(_refused("too_many_dogs", max=4))]
            ids = list(dict.fromkeys(dog_ids))
        dogs, blocks, n = [], [], 0
        for dog_id in ids:
            dog = check_dog_fn(user_id, dog_id)
            card = di.identity_object(dog_id)
            refs = di.reference_images(dog_id)
            entry = {"dog_id": dog_id, "name": dog.get("name"), "breed": dog.get("breed"),
                     "marks_owner": card["marks_owner"], "marks_assistant": card["marks_assistant"],
                     "name_call_recorded": card["name_call_recorded"], "references": []}
            for k, (r, raw) in enumerate(refs, start=1):
                ref = {"ref_id": r["ref_id"], "photo_id": r["photo_id"], "camera": r["camera"], "ir_mode": r["ir_mode"],
                       "added_by": r["added_by"], "owner_confirmed": r["owner_confirmed"], "image_number": None}
                if raw:
                    n += 1
                    ref["image_number"] = n
                    light = "light unknown" if r["ir_mode"] is None else ("night" if r["ir_mode"] else "daylight")
                    conf = "owner confirmed" if r["owner_confirmed"] else "not yet confirmed by owner"
                    blocks += [f"Image {n}: {dog.get('name')}, reference {k} of {len(refs)}, {r['camera']} camera, "
                               f"{light}, {conf}", _jpeg(raw)]
                entry["references"].append(ref)
            dogs.append(entry)
        return [json.dumps({"dogs": dogs, "image_count": n}), *blocks]

    @mcp.tool(name="set_dog_marks", description=DESCRIPTIONS["set_dog_marks"], annotations=control)
    @audited("set_dog_marks")
    async def set_dog_marks(dog_id: str, text: str) -> dict:
        client, user_id = client_fn("set_dog_marks")
        check_dog_fn(user_id, dog_id)
        try:
            return await client.request("PUT", f"/api/dogs/{dog_id}/identity/marks_assistant", json={"text": text})
        except RelayRefusal as e:
            return e.as_result(_status=e.status)

    @mcp.tool(name="save_reference_photo", description=DESCRIPTIONS["save_reference_photo"], annotations=control)
    @audited("save_reference_photo")
    async def save_reference_photo(dog_id: str, photo_id: str) -> dict:
        client, user_id = client_fn("save_reference_photo")
        check_dog_fn(user_id, dog_id)
        try:
            ref = await client.request("POST", f"/api/dogs/{dog_id}/identity/references/from_photo",
                                       json={"photo_id": photo_id})
        except RelayRefusal as e:
            return e.as_result(_status=e.status)
        ref.pop("url", None)
        return {"ok": True, "dog_id": dog_id, **ref}

    @mcp.tool(name="get_unreviewed_treats", description=DESCRIPTIONS["get_unreviewed_treats"], annotations=read)
    @audited("get_unreviewed_treats")
    async def get_unreviewed_treats(since: Optional[str] = None, limit: int = 20) -> dict:
        client, _user_id = client_fn("get_unreviewed_treats")
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 50))}
        if since:
            params["since"] = since
        try:
            return await client.request("GET", "/api/identity/unreviewed_treats", params=params)
        except RelayRefusal as e:
            return e.as_result(_status=e.status)

    @mcp.tool(name="get_treat_evidence", description=DESCRIPTIONS["get_treat_evidence"], annotations=read)
    @audited("get_treat_evidence")
    async def get_treat_evidence(event_id: str) -> list:
        client, _user_id = client_fn("get_treat_evidence")
        try:
            ev = await client.request("GET", f"/api/events/{event_id}/evidence")
        except RelayRefusal as e:
            return [json.dumps(e.as_result(event_id=event_id))]
        if not ev.get("stills"):
            return [json.dumps(_refused("no_evidence", event_id=event_id))]
        stills, blocks = [], []
        for s in ev["stills"]:
            stills.append({k: s.get(k) for k in ("photo_index", "photo_id", "offset_ms", "light_level", "ir_mode",
                                                 "pan_deg", "tilt_deg", "detections")})
            p = di.get_photo(s["photo_id"])
            raw = di.photo_bytes(p) if p else None
            if raw:
                off = s.get("offset_ms")
                secs = (off / 1000.0) if isinstance(off, (int, float)) else di.EVIDENCE_OFFSETS_S[s["photo_index"]]
                blocks += [f"Still {s['photo_index']}: +{secs:.1f} s", _jpeg(raw)]
        out = {"event_id": ev["event_id"], "ts": ev.get("ts"), "intended_for_dog_id": ev.get("intended_for_dog_id"),
               "id_method": ev.get("id_method"), "reason": ev.get("reason"), "stills": stills}
        return [json.dumps(out), *blocks]

    @mcp.tool(name="set_treat_attribution", description=DESCRIPTIONS["set_treat_attribution"], annotations=control)
    @audited("set_treat_attribution")
    async def set_treat_attribution(event_id: str, outcome: str, confidence: float,
                                    eaten_by_dog_id: Optional[str] = None, photo_index: Optional[int] = None,
                                    note: Optional[str] = None) -> dict:
        client, _user_id = client_fn("set_treat_attribution")
        try:
            ev = await client.request("POST", f"/api/events/{event_id}/attribution", json={
                "outcome": outcome, "eaten_by_dog_id": eaten_by_dog_id, "confidence": confidence,
                "photo_index": photo_index, "note": note})
        except RelayRefusal as e:
            return e.as_result(_status=e.status, event_id=event_id)
        data = ev.get("data") or {}
        return {"ok": True, "event_id": ev.get("event_id"), "type": ev.get("type"), "ts": ev.get("ts"),
                **{k: ev.get(k) for k in di.TREAT_READ_FIELDS}, "id_method": data.get("id_method")}

    @mcp.tool(name="set_dog_override", description=DESCRIPTIONS["set_dog_override"], annotations=control)
    @audited("set_dog_override")
    async def set_dog_override(dog_id: str, reason: str, minutes: int = di.OVERRIDE_DEFAULT_MINUTES) -> dict:
        client, user_id = client_fn("set_dog_override")
        check_dog_fn(user_id, dog_id)
        try:
            return await client.request("POST", f"/api/dogs/{dog_id}/override",
                                        json={"minutes": minutes, "reason": reason})
        except RelayRefusal as e:
            return e.as_result(_status=e.status)

    @mcp.tool(name="clear_dog_override", description=DESCRIPTIONS["clear_dog_override"], annotations=control)
    @audited("clear_dog_override")
    async def clear_dog_override(dog_id: str) -> dict:
        client, user_id = client_fn("clear_dog_override")
        check_dog_fn(user_id, dog_id)
        try:
            return {"ok": True, **await client.request("POST", f"/api/dogs/{dog_id}/override/clear")}
        except RelayRefusal as e:
            return e.as_result(_status=e.status)

    @mcp.tool(name="scan_for_dogs", description=DESCRIPTIONS["scan_for_dogs"], annotations=control)
    @audited("scan_for_dogs")
    async def scan_for_dogs(dog_id: str) -> list:
        client, user_id = client_fn("scan_for_dogs")
        check_dog_fn(user_id, dog_id)
        client.timeout = di.SCAN_REPLY_TIMEOUT_S + 10   # the robot has up to 20 s to answer
        try:
            res = await client.request("POST", f"/api/dogs/{dog_id}/scan")
        except RelayRefusal as e:
            return [json.dumps(e.as_result())]
        blocks = []
        for d in res.get("detections") or []:
            p = di.get_photo(d.get("photo_id")) if d.get("photo_id") else None
            raw = di.photo_bytes(p) if p else None
            if raw:
                blocks += [f"Dog {d.get('n')}: pan {d.get('pan_deg')}, offset {d.get('offset_deg')}, conf {d.get('conf')}",
                           _jpeg(raw)]
        return [json.dumps(res), *blocks]

    @mcp.tool(name="look_at", description=DESCRIPTIONS["look_at"], annotations=control)
    @audited("look_at")
    async def look_at(dog_id: str, pan_deg: float, tilt_deg: float) -> dict:
        client, user_id = client_fn("look_at")
        check_dog_fn(user_id, dog_id)
        try:
            return await client.request("POST", f"/api/dogs/{dog_id}/look_at",
                                        json={"pan_deg": pan_deg, "tilt_deg": tilt_deg})
        except RelayRefusal as e:
            return e.as_result(_status=e.status)

    @mcp.tool(name="call_dog", description=DESCRIPTIONS["call_dog"], annotations=control)
    @audited("call_dog")
    async def call_dog(dog_id: str) -> dict:
        client, user_id = client_fn("call_dog")
        check_dog_fn(user_id, dog_id)
        client.timeout = 30   # voice clip + the robot's answer
        try:
            return await client.request("POST", f"/api/dogs/{dog_id}/name_call")
        except RelayRefusal as e:
            return e.as_result(_status=e.status)
