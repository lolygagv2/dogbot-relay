import logging
import time

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.connection_manager import get_connection_manager
from app.models import HealthResponse
from app.routers import activity, auth, device, dogs, events, media, metrics, music, push, releases, schedule, sync, turn, user, voice_commands, websocket
from app.routers import ai, dog_settings, event_store, mission_drafts, replay, robot_control  # Dec 9 demo build (2026-11-06)
from app.routers import robot_state as robot_state_routes  # ROBOT-STATE v2 (2026-11-19)
from app.routers import dog_identity as dog_identity_routes  # Dog Identity v1 (2026-12-01), flag DOG_IDENTITY_ENABLED
from frame_feed import api as frame_feed_api, review as frame_feed_review, store as frame_feed_store  # Frame Feed v1 (2026-12-26), flag FRAME_FEED_ENABLED

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Create FastAPI app
settings = get_settings()
app = FastAPI(
    title=settings.app_name,
    description="Cloud relay server for WIM-Z robot communication",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Configure appropriately for production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(activity.router)
app.include_router(auth.router)
app.include_router(device.router)
app.include_router(dogs.router)
app.include_router(events.router)
app.include_router(media.router)
app.include_router(metrics.router)
app.include_router(music.router)
app.include_router(push.router)
app.include_router(releases.router)
app.include_router(schedule.router)
app.include_router(sync.router)
app.include_router(turn.router)
app.include_router(user.router)
app.include_router(voice_commands.router)
app.include_router(websocket.router)
# Dec 9 demo build (2026-11-06)
app.include_router(event_store.router)
app.include_router(dog_settings.router)
app.include_router(robot_control.router)
app.include_router(replay.router)
app.include_router(mission_drafts.router)
app.include_router(ai.router)
app.include_router(robot_state_routes.router)
app.include_router(dog_identity_routes.router)
app.include_router(frame_feed_api.router)
app.include_router(frame_feed_review.router)


@app.get("/health", response_model=HealthResponse, tags=["Health"])
async def health_check():
    """Server health check endpoint."""
    return HealthResponse(status="ok")


@app.get("/stats", tags=["Health"])
async def get_stats():
    """Get server connection statistics."""
    manager = get_connection_manager()
    return manager.get_stats()


@app.get("/debug/pairing", tags=["Debug"])
async def debug_pairing():
    """Debug endpoint to check device ownership state."""
    manager = get_connection_manager()
    return {
        "device_owners": manager.device_owners,
        "robot_connections": list(manager.robot_connections.keys()),
        "app_connections": {user_id: len(sessions) for user_id, sessions in manager.app_connections.items()}
    }


@app.get("/debug/replay", tags=["Debug"])
async def debug_replay():
    """Debug endpoint showing per-device replay buffer stats."""
    from app.event_buffer import replay_manager
    return replay_manager.stats()


@app.get("/debug/latency", tags=["Debug"])
async def debug_latency(client_ts: int = Query(None, description="Client timestamp in ms (epoch)")):
    """
    Latency measurement endpoint. Returns server timestamp for RTT calculation.

    Usage from robot or app:
      1. Record local timestamp (ms)
      2. GET /debug/latency?client_ts=<your_ms_timestamp>
      3. RTT = local_now - client_ts
      4. One-way estimate = (local_now - client_ts) / 2
      5. Clock skew = server_ts - client_ts - (RTT / 2)
    """
    server_ts = int(time.time() * 1000)
    response = {"server_ts": server_ts}

    if client_ts is not None:
        response["client_ts"] = client_ts
        response["clock_delta_ms"] = server_ts - client_ts

    return response


def _run_retention_cleanup():
    """Apply retention policy: 30d device_events + dedup ledger, 90d activity_events.

    The event store (`events`) is never pruned: long-range trends are served from
    daily_summary / weekly_summary, which are rebuilt from it (2026-11-08)."""
    from app.database import (
        delete_old_activity_events,
        delete_old_events,
        delete_old_processed_events,
    )
    deleted = delete_old_events(days=30)
    if deleted:
        logger.info(f"Retention cleanup: removed {deleted} old device events")

    # Phase 3 / A3: 90-day rolling retention on activity_events
    pruned = delete_old_activity_events(days=90)
    if pruned:
        logger.info(f"Retention cleanup: removed {pruned} old activity events")

    delete_old_processed_events(days=30)

    # Dec 9 demo build (2026-11-06): notify log 30d. Store events are kept forever.
    from app.database import delete_old_notify_log
    delete_old_notify_log(days=30)


async def _photo_expiry_loop():
    """Dog Identity v1: hourly expiry of photos (every kind but reference; unlinked treat stills after
    24 h). Does nothing while DOG_IDENTITY_ENABLED is 0."""
    import asyncio
    from app.services import dog_identity
    while True:
        await asyncio.sleep(3600)
        try:
            if dog_identity.enabled():
                dog_identity.expire_photos()
        except Exception as e:
            logger.error(f"Photo expiry failed: {e}")


async def _frame_feed_cap_loop():
    """Frame Feed v1: hourly check of the 20 GB sample cap. Does nothing while FRAME_FEED_ENABLED is 0."""
    import asyncio
    while True:
        await asyncio.sleep(3600)
        try:
            if frame_feed_store.enabled():
                await asyncio.get_running_loop().run_in_executor(None, frame_feed_store.enforce_cap)
        except Exception as e:
            logger.error(f"Frame Feed storage cap failed: {e}")


async def _daily_cleanup_loop():
    """Run retention cleanup every 24h — the server restarts rarely, so
    startup-only pruning let tables grow unbounded between deploys."""
    import asyncio
    while True:
        await asyncio.sleep(24 * 60 * 60)
        try:
            _run_retention_cleanup()
        except Exception as e:
            logger.error(f"Daily retention cleanup failed: {e}")


@app.on_event("startup")
async def startup_event():
    """Initialize resources on startup."""
    import asyncio

    logger.info(f"Starting {settings.app_name}")
    logger.info(f"Debug mode: {settings.debug}")

    _run_retention_cleanup()
    app.state.cleanup_task = asyncio.create_task(_daily_cleanup_loop())
    app.state.photo_expiry_task = asyncio.create_task(_photo_expiry_loop())
    frame_feed_store.init_tables()
    app.state.frame_feed_cap_task = asyncio.create_task(_frame_feed_cap_loop())

    # Relay contract fix 2026-07-12: collapse any same-name duplicate dog rows
    # that predate honoring the client-supplied id. Dry-run to log the plan,
    # then apply. Idempotent — a no-op once there are no duplicates.
    from app.database import dedupe_duplicate_dogs
    preview = dedupe_duplicate_dogs(dry_run=True)
    if preview["losers"]:
        dedupe_duplicate_dogs(dry_run=False)


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup resources on shutdown."""
    logger.info("Shutting down relay server")
    cleanup_task = getattr(app.state, "cleanup_task", None)
    if cleanup_task:
        cleanup_task.cancel()
    manager = get_connection_manager()
    # Cancel all grace period timers
    for user_id, task in list(manager.grace_timers.items()):
        task.cancel()
        logger.info(f"[SHUTDOWN] Cancelled grace timer for user {user_id}")
    manager.grace_timers.clear()
    manager.grace_webrtc_sessions.clear()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=settings.debug
    )
