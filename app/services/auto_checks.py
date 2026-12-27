"""Autonomous checks (2026-12-26): WIM-Z looks by itself and tells the owner, nobody asking.

Two triggers, both opt-in through the account-wide `auto_checks` setting (default off, app only):
  - sg_photo:     the robot enters Silent Guardian (app, assistant or schedule). The mode never waits
                  for the photo, so a camera problem cannot keep Silent Guardian off.
  - sound_alerts: the robot reports a `sound_alert` event (its own classifier / loudness trigger).

Each check: take a still, have Claude say what the dog is doing, push it to the owner's WIM-Z app.
No dog in the still -> "Dogs are not found". No still -> the push says so. Every outcome is written to
`notify_log`, which also drives the cooldown and the daily limit (so both survive restarts).

The dog is always the one the robot is working with: the session's dog in Silent Guardian, else the dog
selected in the app (robot_state.selected_dog_id). It is read when the check runs, never remembered.
A check never wakes a sleeping robot, and never treats, moves, speaks or changes the mode.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.auth import Actor
from app.config import get_settings
from app.database import count_notify_sent_since, get_dog_by_id, get_dog_owner, insert_notify_log, last_notify_sent
from app.models import AutoChecks

logger = logging.getLogger(__name__)

RULE_SG, RULE_SOUND = "auto_sg_photo", "auto_sound"
SG_COOLDOWN_S = 120        # leaving and re-entering Silent Guardian does not send a second photo
SOUND_MAX_AGE_S = 120      # a buffered event from an offline spell is stored but not acted on
PHOTO_WAIT_S = 12.0
VISION_TIMEOUT_S = 20.0
NOT_FOUND_TEXT = "Dogs are not found"
NO_PHOTO_TEXT = "No photo: the camera did not answer"

_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["dog_visible", "description"],
           "properties": {"dog_visible": {"type": "boolean"}, "description": {"type": "string"}}}
_PROMPT = ("This still was just taken by a home robot that watches the owner's dog. Set dog_visible to true only "
           "if a real dog can be seen. If so, description is one plain phrase of at most 12 words for a phone "
           "notification saying where the dog is and what it is doing, for example \"{name} is lying by the front "
           "door\". Call a single dog {name}; if there are several, say \"the dogs\". Say only what is visible. Do "
           "not describe people. If no dog can be seen, description is an empty string.")

_tasks: set = set()
_locks: dict[tuple[str, str], asyncio.Lock] = {}
_client = None


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()   # no loop (sync test code)
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def config(dog_id: str) -> AutoChecks:
    from app.services import settings_service
    return AutoChecks.model_validate(settings_service.get_value(dog_id, "auto_checks"))


def current_dog(device_id: str) -> Optional[str]:
    from app.services import robot_state
    st = robot_state.get(device_id)
    return st["session_dog_id"] or st["selected_dog_id"]


# ---------------------------------------------------------------- triggers


def on_silent_guardian(device_id: str) -> None:
    """Called by robot_state when a robot enters Silent Guardian. Returns at once."""
    _spawn(_guarded(sg_check(device_id)))


def on_sound_alert(ev: dict) -> None:
    """Called for each newly stored live sound_alert. Returns at once."""
    _spawn(_guarded(sound_check(ev)))


async def _guarded(coro) -> Optional[str]:
    try:
        return await coro
    except Exception as e:
        logger.error(f"[AUTO-CHECK] failed: {type(e).__name__}: {e}")
        return None


async def sg_check(device_id: str) -> str:
    dog_id = current_dog(device_id)
    if not dog_id:
        return "no_dog"
    if not config(dog_id).sg_photo:
        return "off"
    return await _run(device_id, dog_id, RULE_SG, "silent_guardian", f"sg:{device_id}:{uuid.uuid4().hex[:12]}",
                      title="Silent Guardian is on", cooldown_s=SG_COOLDOWN_S)


async def sound_check(ev: dict) -> str:
    device_id, data = ev["device_id"], ev["data"]
    dog_id = ev.get("dog_id") or current_dog(device_id)
    if not dog_id:
        return "no_dog"
    cfg = config(dog_id)
    if not cfg.sound_alerts:
        return "off"
    if (datetime.now(timezone.utc) - datetime.fromisoformat(ev["ts"])).total_seconds() > SOUND_MAX_AGE_S:
        return "stale"
    label = data["label"]
    if cfg.sounds and label not in cfg.sounds:
        return "label_not_selected"
    if data.get("confidence") is not None and data["confidence"] < cfg.min_confidence:
        return "low_confidence"
    return await _run(device_id, dog_id, RULE_SOUND, "sound_alert", ev["event_id"],
                      title=f"WIM-Z heard: {label.replace('_', ' ')}", cooldown_s=cfg.cooldown_s,
                      daily_max=cfg.daily_max, image_url=data.get("image_url"), label=label)


# ---------------------------------------------------------------- the check


async def _run(device_id: str, dog_id: str, rule: str, kind: str, event_id: str, *, title: str, cooldown_s: int,
               daily_max: Optional[int] = None, image_url: Optional[str] = None, label: Optional[str] = None) -> str:
    from app.services import media_files, push_service, settings_service
    owner = get_dog_owner(dog_id)

    def log(outcome: str, body: str = "", image: Optional[str] = None) -> str:
        insert_notify_log(dog_id, owner, rule, event_id, kind, outcome, title, body, image, None)
        logger.info(f"[AUTO-CHECK] {device_id} {kind} for {dog_id}: {outcome} {body!r}")
        return outcome

    if not owner:
        return "no_owner"
    # One at a time per dog and trigger: a second sound during a check sees the first one's cooldown.
    async with _locks.setdefault((dog_id, rule), asyncio.Lock()):
        # Quiet hours hold back the Silent Guardian photo; a sound alert is urgent, like a bark alert.
        if kind == "silent_guardian" and settings_service.in_quiet_hours(dog_id):
            return log("suppressed_quiet")
        last = last_notify_sent(dog_id, rule)
        now = datetime.now(timezone.utc)
        if last and now - datetime.fromisoformat(last) < timedelta(seconds=cooldown_s):
            return log("suppressed_cooldown")
        if daily_max is not None:
            midnight = settings_service.local_now(dog_id).replace(hour=0, minute=0, second=0, microsecond=0)
            if count_notify_sent_since(dog_id, rule, midnight.astimezone(timezone.utc).isoformat()) >= daily_max:
                return log("suppressed_daily_max")

        image_url = image_url or await _photo(dog_id, device_id)
        file = media_files.filename_from_url(image_url)   # the robot may send a full address: keep one form
        image_url = media_files.DOWNLOAD_PREFIX + file if file else None
        name = (get_dog_by_id(dog_id) or {}).get("name") or "Your dog"
        seen = await describe(image_url, name) if image_url else None
        if not image_url:
            body = NO_PHOTO_TEXT
        elif seen is None:
            body = "Photo attached"      # Claude unavailable: the owner still gets the photo
        else:
            body = seen["description"] if seen["dog_visible"] else NOT_FOUND_TEXT
        base = get_settings().public_base_url.rstrip("/")
        outcome = await push_service.send_push(
            user_id=owner, app_type="alert", title=title, body=body,
            data={"type": "alert", "kind": kind, "dog_id": dog_id, "device_id": device_id, "event_id": event_id,
                  "rule_id": rule, "label": label or "", "image_url": image_url or "",
                  "dog_visible": "" if seen is None else str(seen["dog_visible"]).lower()},
            image_url=(base + image_url) if image_url else None)
        return log(outcome, body, image_url)


async def _photo(dog_id: str, device_id: str) -> Optional[str]:
    """A new still from this robot, or None. Never wakes a sleeping robot. Never raises."""
    from app.services import robot_control, robot_state
    if robot_state.get(device_id)["asleep"]:
        return None
    owner = get_dog_owner(dog_id)
    try:
        res = await robot_control.dispatch(dog_id, "take_photo", {"with_hud": False},
                                           Actor(kind="relay", id="auto_check", user_id=owner),
                                           device_id=device_id, allow_relay=True, wait_s=PHOTO_WAIT_S)
    except Exception as e:
        logger.warning(f"[AUTO-CHECK] {device_id}: photo refused: {getattr(e, 'detail', e)}")
        return None
    r = res.get("result") or {}
    inner = r.get("result") if isinstance(r.get("result"), dict) else {}
    url = inner.get("image_url") or inner.get("url")
    if r.get("success") is not True or not url:
        logger.warning(f"[AUTO-CHECK] {device_id}: no photo (timed_out={bool(res.get('timed_out'))}, "
                       f"error={r.get('error')})")
        return None
    return url


async def describe(image_url: str, name: str) -> Optional[dict]:
    """{dog_visible, description} from Claude, or None when it could not look. Never raises."""
    global _client
    from app.services import media_files
    path = media_files.resolve(media_files.filename_from_url(image_url) or "")
    if not path:
        return None
    s = get_settings()
    try:
        import anthropic
        if _client is None:
            _client = anthropic.AsyncAnthropic(api_key=s.anthropic_api_key or None, timeout=VISION_TIMEOUT_S,
                                               max_retries=1)
        image = {"type": "base64", "media_type": media_files.media_type_for(path),
                 "data": base64.b64encode(path.read_bytes()).decode()}
        resp = await _client.messages.create(
            model=s.agent_model, max_tokens=1500,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": _SCHEMA}},
            messages=[{"role": "user", "content": [{"type": "image", "source": image},
                                                   {"type": "text", "text": _PROMPT.format(name=name)}]}])
        out: Any = json.loads("".join(b.text for b in resp.content if b.type == "text"))
        text = " ".join(str(out["description"]).split())[:140]
        return {"dog_visible": out["dog_visible"] is True, "description": text or f"{name} is in view"}
    except Exception as e:
        logger.warning(f"[AUTO-CHECK] could not describe the photo: {type(e).__name__}: {str(e)[:200]}")
        return None
