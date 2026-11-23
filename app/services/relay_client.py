"""Async HTTP client for the relay's internal API (Dec 9 demo build, 2026-11-06).

Used by the MCP server (actor `connector:<client_id>`) and the voice agent (actor
`agent`). Both run as separate processes on the same box and never import the relay's
connection manager; every robot interaction goes through these endpoints so the
relay's guards (treat cap, quiet-hours widen-only, command allowlist) apply uniformly.

Relay refusals (guards, offline robot, unknown sound/mission, validation) are raised
as `RelayRefusal` so callers can turn them into plain tool results the assistant can
voice. Infrastructure failures raise `RelayError`.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

REFUSAL_STATUSES = {403, 404, 409, 422, 429, 504}   # 504 = robot_timeout -> {ok:false, refused, reason}


class RelayRefusal(Exception):
    def __init__(self, status: int, code: str, detail: dict):
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.detail = detail

    def as_result(self, **extra: Any) -> dict:
        out = {"ok": False, "refused": True, "reason": self.code}
        for k, v in self.detail.items():
            if k not in ("code",) and v is not None:
                out[k] = v
        out.update(extra)
        return out


class RelayError(Exception):
    pass


class RelayClient:
    def __init__(self, actor: str, user_id: str, timeout: float = 15.0):
        s = get_settings()
        if not s.internal_api_token:
            raise RelayError("INTERNAL_API_TOKEN is not configured")
        self.base = s.relay_base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {s.internal_api_token}",
            "X-Actor": actor,
            "X-On-Behalf-Of": user_id,
        }
        self.timeout = timeout

    async def request(self, method: str, path: str, *, json: Any = None, params: Optional[dict] = None) -> Any:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.request(method, self.base + path, json=json, params=params, headers=self.headers)
        except httpx.HTTPError as e:
            raise RelayError(f"relay unreachable: {e}") from e
        return self._handle(resp)

    def _handle(self, resp: httpx.Response) -> Any:
        if resp.status_code in (200, 201, 202):
            return resp.json() if resp.content else {}
        try:
            body = resp.json()
        except ValueError:
            body = {"detail": resp.text[:200]}
        detail = body.get("detail", body) if isinstance(body, dict) else {"detail": body}
        if not isinstance(detail, dict):
            detail = {"detail": detail}
        code = str(detail.get("code") or detail.get("guard") or f"http_{resp.status_code}")
        if resp.status_code in REFUSAL_STATUSES:
            raise RelayRefusal(resp.status_code, code, detail)
        raise RelayError(f"relay {resp.status_code}: {code}")

    # ---- convenience wrappers ----

    async def get_summary(self, dog_id: str, date: str = "today", refresh: bool = False) -> dict:
        return await self.request("GET", f"/summary/{dog_id}/{date}", params={"refresh": "1"} if refresh else None)

    async def get_week_summary(self, dog_id: str, date: str = "today", refresh: bool = False) -> dict:
        return await self.request("GET", f"/summary/{dog_id}/week/{date}", params={"refresh": "1"} if refresh else None)

    async def trick_history(self, dog_id: str, days: int = 30, recent: int = 10) -> dict:
        return await self.request("GET", f"/api/dogs/{dog_id}/tricks/history", params={"days": days, "recent": recent})

    async def list_events(self, dog_id: str, since: Optional[str] = None, until: Optional[str] = None,
                          types: Optional[list[str]] = None, limit: int = 50, order: str = "desc") -> dict:
        params: dict[str, Any] = {"limit": limit, "order": order}
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        if types:
            params["type"] = ",".join(types)
        return await self.request("GET", f"/api/dogs/{dog_id}/events", params=params)

    async def get_status(self, dog_id: str) -> dict:
        return await self.request("GET", f"/api/dogs/{dog_id}/status")

    async def get_settings(self, dog_id: str) -> dict:
        return await self.request("GET", f"/api/dogs/{dog_id}/settings")

    async def get_setting(self, dog_id: str, key: str) -> dict:
        return await self.request("GET", f"/api/dogs/{dog_id}/settings/{key}")

    async def put_setting(self, dog_id: str, key: str, value: Any, expected_version: Optional[int] = None) -> dict:
        body: dict[str, Any] = {"value": value}
        if expected_version is not None:
            body["expected_version"] = expected_version
        return await self.request("PUT", f"/api/dogs/{dog_id}/settings/{key}", json=body)

    async def reset_setting(self, dog_id: str, key: str) -> dict:
        return await self.request("POST", f"/api/dogs/{dog_id}/settings/{key}/reset")

    async def command(self, dog_id: str, command: str, data: Optional[dict] = None,
                      device_id: Optional[str] = None, wait_s: Optional[float] = None) -> dict:
        body: dict[str, Any] = {"command": command, "data": data or {}}
        if device_id:
            body["device_id"] = device_id
        if wait_s:
            body["wait_s"] = wait_s
        timeout = self.timeout + (wait_s or 0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(self.base + f"/api/dogs/{dog_id}/command", json=body, headers=self.headers)
        except httpx.HTTPError as e:
            raise RelayError(f"relay unreachable: {e}") from e
        return self._handle(resp)

    async def select_dog(self, device_id: str, dog_id: Optional[str]) -> dict:
        """H2: store the selected dog for one robot (ROBOT-STATE v2). Returns the robot_state object."""
        return await self.request("POST", f"/api/devices/{device_id}/selected_dog", json={"dog_id": dog_id})

    async def device_command(self, device_id: str, command: str, data: Optional[dict] = None) -> dict:
        """A robot command that needs no dog (play_tts with no dog selected)."""
        return await self.request("POST", f"/api/devices/{device_id}/command", json={"command": command,
                                                                                     "data": data or {}})

    async def speak(self, dog_id: str, text: str) -> dict:
        """Robot says `text` in the WIM-Z voice. The relay picks the voice; there is no voice parameter."""
        return await self.request("POST", f"/api/dogs/{dog_id}/speak", json={"text": text})

    async def create_draft(self, dog_id: str, draft: dict, warnings: Optional[list[str]] = None, note: str = "") -> dict:
        return await self.request("POST", f"/api/dogs/{dog_id}/missions/drafts",
                                  json={"draft": draft, "warnings": warnings or [], "note": note})

    async def get_draft(self, dog_id: str, draft_id: str) -> dict:
        return await self.request("GET", f"/api/dogs/{dog_id}/missions/drafts/{draft_id}")

    async def get_bytes(self, path: str) -> tuple[bytes, str]:
        """Fetch a still (event photo / fresh snapshot). Returns (bytes, content_type)."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(self.base + path, headers=self.headers)
        except httpx.HTTPError as e:
            raise RelayError(f"relay unreachable: {e}") from e
        if resp.status_code == 200:
            return resp.content, resp.headers.get("content-type", "application/octet-stream")
        self._handle(resp)  # raises RelayRefusal / RelayError
        raise RelayError("unexpected")  # pragma: no cover

    async def event_photo(self, dog_id: str, event_id: str) -> tuple[bytes, str]:
        return await self.get_bytes(f"/api/dogs/{dog_id}/events/{event_id}/photo")

    async def still(self, dog_id: str, image_url: str) -> tuple[bytes, str]:
        name = image_url.rsplit("/", 1)[-1]
        return await self.get_bytes(f"/api/dogs/{dog_id}/media/{name}")

    async def transcript(self, dog_id: str, role: str, text: str) -> None:
        try:
            await self.request("POST", f"/api/dogs/{dog_id}/agent/transcript", json={"role": role, "text": text[:2000]})
        except (RelayRefusal, RelayError) as e:
            logger.debug(f"[RELAY] transcript not forwarded: {e}")
