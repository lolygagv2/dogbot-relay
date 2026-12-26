"""Scopes, per-tool authorization and the audit wrapper for the MCP server.

Scope model (per-assistant tokens):
  read      summaries, events, trend, missions list, robot status (always granted)
  settings  quiet hours, music plan
  missions  draft + schedule missions
  physical  give a treat, send the robot somewhere, speak through it

Scopes are enforced per tool (not at the transport) so a read-only token can still
list and call read tools; a missing scope surfaces as an actionable ToolError.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import time
from typing import Any, Callable, Optional

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError

from app.mcp_server import oauth_db

logger = logging.getLogger(__name__)

ALL_SCOPES = ["read", "settings", "missions", "physical", "photos", "camera", "listen", "ultrasonic"]
SCOPE_LABELS = {
    "read": "Read summaries, events and robot status",
    "settings": "Change quiet hours, music, Silent Guardian (on/off and sensitivity), Coach mode on/off, sleep / wake, which dog WIM-Z is with, the diffuser smart plug on/off, treat-time windows and notification rules",
    "missions": "See, schedule and cancel missions (training, Silent Guardian, Coach)",
    "physical": "Give a treat, move the robot or the camera, or speak through it",
    "photos": "See snapshots WIM-Z already took",
    "camera": "Ask WIM-Z to take a new snapshot (never live video)",
    "listen": "Ask WIM-Z to listen for up to 15 seconds and hear the recording",
    "ultrasonic": "Play an ultrasonic tone through WIM-Z when you ask (up to 5 seconds)",
}
# Dog Identity v1 (2026-12-01): the `identity` scope is never offered on the consent screen or at
# registration (it is not in ALL_SCOPES). The owner turns it on per assistant in the app
# (PUT /api/dogs/{dog_id}/ai/connectors/{client_id}/scopes); tokens then carry it through refreshes.
IDENTITY_SCOPE = "identity"
SCOPE_LABELS_IDENTITY = "Record which dog ate a treat, keep notes and reference photos of your dogs, and switch the active dog for a while"
# Off by default on the consent screen even when requested (PHOTO ACCESS 2026-11-06).
OPT_IN_SCOPES = {"photos", "camera", "listen", "ultrasonic"}
TOOL_SCOPES = {
    "get_dogs": "read", "get_day_summary": "read", "get_events": "read", "get_trend": "read",
    "get_missions": "read", "get_robot_status": "read",
    "set_quiet_hours": "settings", "set_music": "settings", "set_sg_sensitivity": "settings", "set_silent_guardian": "settings",
    "set_treat_schedule": "settings", "set_notify_rule": "settings", "set_coach": "settings", "set_smart_plug": "settings",
    "set_sleep": "settings", "select_dog": "settings", "set_volume": "settings",
    "get_trick_history": "read",
    "get_schedule": "missions", "schedule_mission": "missions", "cancel_mission": "missions",
    "give_treat": "physical", "go_to": "physical", "move": "physical", "speak": "physical", "look": "physical",
    "get_event_photo": "photos", "take_photo": "camera", "listen": "listen", "play_ultrasonic": "ultrasonic",
    # Dog Identity v1 (C10); only listed while DOG_IDENTITY_ENABLED=1
    "get_dog_identity": "photos", "set_dog_marks": IDENTITY_SCOPE, "save_reference_photo": IDENTITY_SCOPE,
    "get_unreviewed_treats": "read", "get_treat_evidence": "photos", "set_treat_attribution": IDENTITY_SCOPE,
    "set_dog_override": "settings", "clear_dog_override": "settings", "scan_for_dogs": "camera",
    "look_at": "physical", "call_dog": "physical",
}
# scan_for_dogs needs camera "plus whatever look needs" (physical): checked in the tool.
EXTRA_TOOL_SCOPES = {"scan_for_dogs": ("physical",)}


def normalize_scopes(scopes: list[str], allow_identity: bool = False) -> list[str]:
    """Known scopes, read first. `identity` survives only where allow_identity (minting / refreshing a
    grant the owner already widened in the app), never from an authorization request."""
    out = ["read"]
    for sc in scopes:
        if (sc in ALL_SCOPES or (allow_identity and sc == IDENTITY_SCOPE)) and sc not in out:
            out.append(sc)
    return out


def current_token() -> AccessToken:
    token = get_access_token()
    if token is None:
        raise ToolError("Not authenticated with WIM-Z.")
    return token


def require_scope(tool_name: str) -> AccessToken:
    token = current_token()
    for extra in EXTRA_TOOL_SCOPES.get(tool_name, ()):
        if extra not in token.scopes:
            label = SCOPE_LABELS.get(extra, extra)
            raise ToolError(
                f"This assistant was not granted the '{extra}' permission for WIM-Z "
                f"({label}). Re-connect WIM-Z and tick '{label}' on the consent screen."
            )
    needed = TOOL_SCOPES.get(tool_name, "read")
    if needed not in token.scopes and needed != "read":
        if needed == IDENTITY_SCOPE:
            raise ToolError(
                f"This assistant was not granted the 'identity' permission for WIM-Z "
                f"({SCOPE_LABELS_IDENTITY}). The owner can turn it on for this assistant in the WIM-Z app, "
                f"under Connected AI."
            )
        label = SCOPE_LABELS.get(needed, needed)
        raise ToolError(
            f"This assistant was not granted the '{needed}' permission for WIM-Z "
            f"({label}). Re-connect WIM-Z and tick '{label}' on the consent screen."
        )
    return token


def actor_label(token: Optional[AccessToken]) -> str:
    return f"connector:{token.client_id}" if token else "connector:unknown"


def _summarize(result: Any) -> str:
    try:
        if isinstance(result, dict):
            keys = ", ".join(list(result.keys())[:12])
            flags = []
            for k in ("ok", "refused", "reason"):
                if k in result:
                    flags.append(f"{k}={result[k]}")
            return (" ".join(flags) + " | keys: " + keys)[:512]
        return str(result)[:512]
    except Exception:  # pragma: no cover
        return "?"


def audited(tool_name: str) -> Callable:
    """Wrap an async tool: records every call (ok / refused / denied_scope / error) in mcp_audit."""
    def deco(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = time.monotonic()
            token = get_access_token()
            outcome, summary, relay_status = "ok", None, None
            try:
                result = await fn(*args, **kwargs)
                if isinstance(result, dict) and result.get("refused"):
                    outcome = "refused"
                    relay_status = result.get("_status")
                    result.pop("_status", None)
                elif isinstance(result, list) and any(isinstance(b, str) and '"refused": true' in b for b in result):
                    outcome = "refused"
                summary = _summarize(result) if not isinstance(result, list) else f"{len(result)} content block(s)"
                return result
            except ToolError as e:
                outcome = "denied_scope" if "permission" in str(e) else "error"
                summary = str(e)[:512]
                raise
            except Exception as e:
                outcome = "error"
                summary = f"{type(e).__name__}: {e}"[:512]
                logger.exception(f"[MCP] tool {tool_name} failed")
                raise ToolError(f"{tool_name} failed: {type(e).__name__}") from e
            finally:
                dur = int((time.monotonic() - t0) * 1000)
                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, functools.partial(
                        oauth_db.insert_audit,
                        actor_label(token), tool_name, outcome,
                        client_id=token.client_id if token else None,
                        client_name=(token.claims or {}).get("client_name") if token else None,
                        user_id=token.subject if token else None,
                        dog_id=kwargs.get("dog_id"),
                        scopes=token.scopes if token else None,
                        input_obj=kwargs, relay_status=relay_status,
                        result_summary=summary, duration_ms=dur,
                    ))
                except Exception as e:  # pragma: no cover
                    logger.warning(f"[MCP] audit write failed: {e}")
        return wrapper
    return deco
