"""python -m frame_feed.export --set ruler|all --out DIR

Writes images/<sample_id>.jpg and labels.jsonl: one line per sample with its fields, all its labels, and
session_id, day, label, label_by, label_confidence (frame_feed/counts.py)."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


def export(which: str, out: Path) -> int:
    from app.database import db_connection
    from frame_feed import counts, store
    store.init_tables()
    (out / "images").mkdir(parents=True, exist_ok=True)
    n, extra = 0, counts.annotated()
    keys = ("session_id", "day", "label", "label_by", "label_confidence")
    with db_connection() as conn, open(out / "labels.jsonl", "w") as f:
        where = "WHERE in_ruler = 1" if which == "ruler" else ""
        for r in conn.execute(f"SELECT * FROM frame_sample {where} ORDER BY received_at, rowid").fetchall():
            src = store.image_path(r["sample_id"])
            if not src.is_file():
                print(f"image missing, skipped: {r['sample_id']}", file=sys.stderr)
                continue
            shutil.copyfile(src, out / "images" / src.name)
            labels = conn.execute("SELECT * FROM frame_label WHERE sample_id = ? ORDER BY created_at, rowid",
                                  (r["sample_id"],)).fetchall()
            f.write(json.dumps({**store.sample_dict(r), **{k: extra[r["sample_id"]][k] for k in keys}, "labels": [store.label_dict(x) for x in labels]}) + "\n")
            n += 1
    return n


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m frame_feed.export")
    p.add_argument("--set", required=True, choices=("ruler", "all"), dest="which")
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args()
    print(f"exported {export(a.which, a.out)} samples to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
