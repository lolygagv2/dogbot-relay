"""python -m frame_feed.import_folder --dir DIR --owner OWNER_ID --camera-id TEXT

Load a folder of JPEG / PNG pictures as frame samples (reason import)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

IMPORT_LONG_EDGE_PX = 1024


def import_folder(folder: Path, owner: str, camera_id: str) -> int:
    from fastapi import HTTPException

    from app.services.dog_identity import reencode_jpeg, uuid7
    from frame_feed import store
    store.init_tables()
    done = 0
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            continue
        try:
            jpeg = reencode_jpeg(p.read_bytes(), IMPORT_LONG_EDGE_PX)   # downscale only, no EXIF
        except HTTPException:
            print(f"skipped, not a readable picture: {p.name}", file=sys.stderr)
            continue
        store.add_sample({"sample_id": uuid7(), "owner_user_id": owner, "captured_at": store.now_iso(),
                          "reason": "import", "camera_id": camera_id}, jpeg)
        done += 1
    return done


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m frame_feed.import_folder")
    p.add_argument("--dir", required=True, type=Path)
    p.add_argument("--owner", required=True)
    p.add_argument("--camera-id", required=True)
    a = p.parse_args()
    from app.database import get_user_by_id
    if not a.dir.is_dir():
        p.error(f"not a folder: {a.dir}")
    if not get_user_by_id(a.owner):
        p.error(f"no such owner: {a.owner}")
    print(f"imported {import_folder(a.dir, a.owner, a.camera_id)} samples")
    return 0


if __name__ == "__main__":
    sys.exit(main())
