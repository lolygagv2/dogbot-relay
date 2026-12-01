"""AI connectors + voice-agent transcript routes for the app (amendment 2026-11-06).

GET  /api/dogs/{dog_id}/ai/connectors                     -> {connector_url, assistants[]}
GET  /api/ai/connections[?dog_id=]                         alias of the above (the app build calls this)
POST /api/dogs/{dog_id}/ai/connectors/{client_id}/revoke
POST /api/dogs/{dog_id}/ai/revoke_all
GET  /api/dogs/{dog_id}/ai/audit?limit=50
POST /api/dogs/{dog_id}/agent/transcript                  agent (internal) -> WS agent_transcript to the owner's apps

App JWT, owner or caretaker of the dog (viewers get 403 owner_or_caretaker_only).
Reads the shared oauth_clients / oauth_tokens / mcp_audit tables written by the MCP and
agent processes (same SQLite file).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from app.auth import Actor, check_dog_access, resolve_actor
from app.config import get_settings
from app.mcp_server import oauth_db
from app.models import AgentTranscriptIn

logger = logging.getLogger(__name__)
router = APIRouter(tags=["AI connectors"])


def _app_only(actor: Actor) -> None:
    if actor.kind not in ("app", "admin"):
        raise HTTPException(status_code=403, detail={"code": "app_only"})


def _owner_or_caretaker(actor: Actor, dog_id: str) -> None:
    """App JWT for the dog's owner or caretaker (viewers may not see or manage AI connectors)."""
    from app.database import get_user_dog_role
    _app_only(actor)
    check_dog_access(actor, dog_id)
    if actor.kind == "app" and get_user_dog_role(actor.user_id, dog_id) not in ("owner", "caretaker"):
        raise HTTPException(status_code=403, detail={"code": "owner_or_caretaker_only"})


@router.get("/api/dogs/{dog_id}/ai/connectors")
async def list_connectors(dog_id: str, actor: Actor = Depends(resolve_actor)):
    _owner_or_caretaker(actor, dog_id)
    return _connectors_body(actor.user_id)


@router.get("/api/ai/connections")
async def list_connections_alias(dog_id: Optional[str] = Query(default=None), actor: Actor = Depends(resolve_actor)):
    """Alias of GET /api/dogs/{dog_id}/ai/connectors. Connectors are per user, so the body is the
    same. With dog_id: the same owner-or-caretaker check; without: owner or caretaker of any dog."""
    if dog_id:
        return await list_connectors(dog_id, actor=actor)
    _app_only(actor)
    if actor.kind == "app":
        from app.database import db_connection
        with db_connection() as conn:
            ok = conn.execute("SELECT 1 FROM user_dogs WHERE user_id = ? AND role IN ('owner', 'caretaker') LIMIT 1",
                              (actor.user_id,)).fetchone()
        if not ok:
            raise HTTPException(status_code=403, detail={"code": "owner_or_caretaker_only"})
    return _connectors_body(actor.user_id)


def _connectors_body(user_id: str) -> dict:
    s = get_settings()
    base = (s.mcp_public_base_url or s.public_base_url).rstrip("/")
    return {"connector_url": f"{base}/mcp", "assistants": oauth_db.list_connectors_for_user(user_id)}


@router.post("/api/dogs/{dog_id}/ai/connectors/{client_id}/revoke")
async def revoke_connector(dog_id: str, client_id: str, actor: Actor = Depends(resolve_actor)):
    _owner_or_caretaker(actor, dog_id)
    n = oauth_db.revoke_client_for_user(client_id, actor.user_id)
    logger.info(f"[AI] {actor.label} revoked connector {client_id}: {n} token(s)")
    return {"client_id": client_id, "revoked": n}


@router.put("/api/dogs/{dog_id}/ai/connectors/{client_id}/scopes")
async def set_connector_scopes(dog_id: str, client_id: str, body: dict = Body(...),
                               actor: Actor = Depends(resolve_actor)):
    """Dog Identity v1 (Morgan option A, 2026-12-01): the Connected AI screen writes an assistant's scope
    list, e.g. to turn the `identity` scope on. Body {"scopes": [...]}: the full list wanted. `read` is
    always kept. Answers with the assistant entry as GET .../ai/connectors lists it."""
    from app.mcp_server.authz import ALL_SCOPES, IDENTITY_SCOPE, normalize_scopes
    from app.services import dog_identity
    dog_identity.require_enabled()
    _owner_or_caretaker(actor, dog_id)
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not all(isinstance(x, str) for x in scopes):
        raise HTTPException(status_code=422, detail={"code": "invalid_scopes"})
    unknown = [x for x in scopes if x not in ALL_SCOPES and x != IDENTITY_SCOPE]
    if unknown:
        raise HTTPException(status_code=422, detail={"code": "unknown_scope", "scopes": unknown})
    current = next((a for a in oauth_db.list_connectors_for_user(actor.user_id) if a["client_id"] == client_id), None)
    if not current:
        raise HTTPException(status_code=404, detail={"code": "connector_not_found"})
    n = oauth_db.set_scopes_for_client_user(client_id, actor.user_id, normalize_scopes(scopes, allow_identity=True))
    logger.info(f"[AI] {actor.label} set scopes of {client_id} to {scopes} ({n} token(s))")
    return next(a for a in oauth_db.list_connectors_for_user(actor.user_id) if a["client_id"] == client_id)


@router.post("/api/dogs/{dog_id}/ai/revoke_all")
async def revoke_all(dog_id: str, actor: Actor = Depends(resolve_actor)):
    _owner_or_caretaker(actor, dog_id)
    n = oauth_db.revoke_all_for_user(actor.user_id)
    logger.info(f"[AI] {actor.label} revoked all connectors: {n} token(s)")
    return {"revoked": n}


@router.get("/api/dogs/{dog_id}/ai/audit")
async def ai_audit(dog_id: str, limit: int = Query(default=50, ge=1, le=500), actor: Actor = Depends(resolve_actor)):
    _owner_or_caretaker(actor, dog_id)
    return {"dog_id": dog_id, "entries": oauth_db.list_audit_for_user(actor.user_id, dog_id, limit)}


@router.post("/api/dogs/{dog_id}/agent/transcript", status_code=202)
async def agent_transcript(dog_id: str, body: AgentTranscriptIn, actor: Actor = Depends(resolve_actor)):
    if actor.kind not in ("agent", "admin"):
        raise HTTPException(status_code=403, detail={"code": "agent_only"})
    owner = check_dog_access(actor, dog_id)
    from app.connection_manager import get_connection_manager
    sent = await get_connection_manager().send_to_user_apps(owner or actor.user_id, {
        "type": "agent_transcript", "dog_id": dog_id, "role": body.role, "text": body.text,
        "ts": body.ts or datetime.now(timezone.utc).isoformat(),
    })
    return {"forwarded_to": sent}
