"""Media file storage shared by the upload router, the event store and the photo routes.

Files live in `media_storage_dir` (default <repo>/data/media, persistent across reboots).
Retention: video 1 h, audio clips (listen) 1 h, stills 24 h, and stills pinned by `pin_media` (treat snapshots) 7 days
(PHOTO ACCESS amendment 2026-11-06). Pins are sidecar files `<name>.ttl` holding the TTL in
seconds, so they survive restarts. Seed media under <repo>/seeds/media is read-only and never
expires; it is served as `seed_<file name>` (a file already named seed_* keeps its name), so a
replay seed can link any still or clip dropped there by file name (find_seed_media).
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional

from app.config import get_settings

logger = logging.getLogger(__name__)

VIDEO_TTL_S = 3600
AUDIO_TTL_S = 3600   # listen() clips
IMAGE_TTL_S = 24 * 3600
TREAT_STILL_TTL_S = 7 * 24 * 3600
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}
VIDEO_EXTS = {".mp4", ".mov"}
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
               ".mp4": "video/mp4", ".mov": "video/quicktime",
               ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
               ".flac": "audio/flac", ".aac": "audio/aac"}
DOWNLOAD_PREFIX = "/api/media/download/"
SEEDS_MEDIA_DIR = Path(__file__).parent.parent.parent / "seeds" / "media"


def media_dir() -> Path:
    s = get_settings()
    d = Path(s.media_storage_dir) if s.media_storage_dir else Path(__file__).parent.parent.parent / "data" / "media"
    d.mkdir(parents=True, exist_ok=True)
    return d


def media_type_for(path: Path) -> str:
    return MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def filename_from_url(url: Optional[str]) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    url = url.removeprefix(get_settings().public_base_url.rstrip("/"))   # take_photo answers with the full address
    if not url.startswith(DOWNLOAD_PREFIX):
        return None
    name = os.path.basename(url[len(DOWNLOAD_PREFIX):])
    return name or None


def resolve(filename: str) -> Optional[Path]:
    """Stored file for a download name, or a seed still; None if missing/expired."""
    safe = os.path.basename(filename or "")
    if not safe:
        return None
    p = media_dir() / safe
    if p.is_file():
        # Expired files count as gone even before cleanup_old_files (which only runs on upload) deletes them.
        if time.time() - p.stat().st_mtime > _ttl_for(p):
            return None
        return p
    if safe.startswith("seed_"):
        for sp in (SEEDS_MEDIA_DIR / safe, SEEDS_MEDIA_DIR / safe[len("seed_"):]):
            if sp.is_file():
                return sp
    return None


def find_seed_media(name: str, exts: set[str]) -> Optional[str]:
    """Download URL for a file in seeds/media, by file name. If that exact file is missing, a file
    with the same stem and another allowed extension is used (bezik_asleep.jpg -> bezik_asleep.png).
    None if nothing is there."""
    base = os.path.basename(str(name or ""))
    if not base or not SEEDS_MEDIA_DIR.is_dir():
        return None
    hit = SEEDS_MEDIA_DIR / base
    if not (hit.is_file() and hit.suffix.lower() in exts):
        stem = Path(base).stem
        hit = next((p for p in sorted(SEEDS_MEDIA_DIR.iterdir())
                    if p.is_file() and p.stem == stem and p.suffix.lower() in exts), None)
    if hit is None:
        return None
    served = hit.name if hit.name.startswith("seed_") else f"seed_{hit.name}"
    return DOWNLOAD_PREFIX + served


def pin_media(url_or_name: str, ttl_seconds: int = TREAT_STILL_TTL_S) -> bool:
    """Extend a stored file's lifetime (sidecar TTL). Returns True if the file exists."""
    name = filename_from_url(url_or_name) or os.path.basename(url_or_name or "")
    if not name or name.startswith("seed_"):
        return bool(name)
    p = media_dir() / name
    if not p.is_file():
        return False
    try:
        (media_dir() / f"{name}.ttl").write_text(str(int(ttl_seconds)))
    except OSError as e:  # pragma: no cover
        logger.warning(f"[MEDIA] pin failed for {name}: {e}")
        return False
    return True


def _ttl_for(path: Path) -> int:
    side = path.with_name(path.name + ".ttl")
    if side.is_file():
        try:
            return int(side.read_text().strip())
        except (ValueError, OSError):
            pass
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return IMAGE_TTL_S
    return AUDIO_TTL_S if ext in AUDIO_EXTS else VIDEO_TTL_S


def cleanup_old_files() -> int:
    now = time.time()
    count = 0
    try:
        for path in media_dir().iterdir():
            if not path.is_file() or path.suffix == ".ttl":
                continue
            if now - path.stat().st_mtime > _ttl_for(path):
                path.unlink(missing_ok=True)
                path.with_name(path.name + ".ttl").unlink(missing_ok=True)
                count += 1
        # orphan sidecars
        for side in media_dir().glob("*.ttl"):
            if not side.with_name(side.name[:-4]).exists():
                side.unlink(missing_ok=True)
    except Exception as e:  # pragma: no cover
        logger.error(f"[MEDIA-CLEANUP] Error: {e}")
    if count:
        logger.info(f"[MEDIA-CLEANUP] Removed {count} expired file(s)")
    return count
