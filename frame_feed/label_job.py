"""python -m frame_feed.label_job [--limit N] [--model MODEL] [--only-ruler]

The nightly label job (L2): sends new samples to Claude as Message Batches and stores the answers. The
only code in this package that calls a model. Claude never sees what the robot or the owner thought
(no local_label, cue, tag_text, reason or dog name)."""
from __future__ import annotations

import argparse
import base64
import fcntl
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.config import get_settings
from frame_feed import contract as c

logger = logging.getLogger("frame_feed.label_job")

MAX_ATTEMPTS = 3
# Sonnet 5.6 thinks inside max_tokens on hard pictures and was cut off at 300 (2 of 100, twice, 2026-12-27).
# Only tokens used are billed.
MAX_TOKENS = 2000
BURST_SETTLE_MIN = 10
BATCH_MAX_REQUESTS = 200
BATCH_MAX_BYTES = 64 * 1024 * 1024
POLL_S = 60
BATCH_MAX_WAIT_S = 26 * 3600


class BadResult(Exception):
    """A result that must not be stored."""


def api_key() -> str:
    s = get_settings()
    return s.frame_label_anthropic_api_key or s.anthropic_api_key


# ---------------------------------------------------------------- what to label


def pick_frames(samples: list[dict]) -> list[dict]:
    """At most 8 of a burst, in order: the first, the last, and the rest spread evenly between."""
    n, k = len(samples), c.FF_LABEL_BURST_MAX_FRAMES
    if n <= k:
        return samples
    return [samples[round(i * (n - 1) / (k - 1))] for i in range(k)]


def pending_units(limit: int) -> list[dict]:
    """Requests to send, oldest first: {custom_id, samples (all of it), picked, burst_id}."""
    from app.database import db_connection
    from app.services.dog_identity import iso_ms
    settled = iso_ms(datetime.now(timezone.utc) - timedelta(minutes=BURST_SETTLE_MIN))
    units: list[dict] = []
    with db_connection() as conn:
        heads = conn.execute(
            """SELECT MIN(received_at) AS t, burst_id, CASE WHEN burst_id IS NULL THEN sample_id END AS single
               FROM frame_sample s WHERE label_state = 'pending' AND label_attempts < ?
                 AND (burst_id IS NULL OR
                      (SELECT MAX(received_at) FROM frame_sample b WHERE b.burst_id = s.burst_id) < ?)
               GROUP BY burst_id, single ORDER BY t LIMIT ?""", (MAX_ATTEMPTS, settled, limit)).fetchall()
        for h in heads:
            if h["single"]:
                rows = conn.execute("SELECT * FROM frame_sample WHERE sample_id = ?", (h["single"],)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM frame_sample WHERE burst_id = ? AND label_state = 'pending' "
                                    "AND label_attempts < ? ORDER BY burst_seq", (h["burst_id"], MAX_ATTEMPTS)).fetchall()
            samples = [dict(r) for r in rows]
            units.append({"custom_id": f"b_{h['burst_id']}" if h["burst_id"] else f"s_{h['single']}",
                          "burst_id": h["burst_id"], "samples": samples, "picked": pick_frames(samples)})
    return units


def ruler_units(model: str, limit: int) -> list[dict]:
    """Every ruler sample with no claude row for this model, each as a single request."""
    from app.database import db_connection
    with db_connection() as conn:
        rows = conn.execute(
            """SELECT * FROM frame_sample s WHERE in_ruler = 1 AND NOT EXISTS (SELECT 1 FROM frame_label l
                   WHERE l.sample_id = s.sample_id AND l.source = 'claude' AND l.model = ?)
               ORDER BY received_at LIMIT ?""", (model, limit)).fetchall()
    return [{"custom_id": f"s_{r['sample_id']}", "burst_id": None, "samples": [dict(r)], "picked": [dict(r)]}
            for r in rows]


# ---------------------------------------------------------------- requests


def build_request(unit: dict, model: str) -> dict:
    from frame_feed import store

    def image(s: dict) -> dict:
        data = base64.b64encode(store.image_path(s["sample_id"]).read_bytes()).decode()
        return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}

    burst = bool(unit["burst_id"])
    content: list[dict] = []
    for s in unit["picked"]:
        if burst:
            content.append({"type": "text", "text": f"Frame {s['burst_seq']}:"})
        content.append(image(s))
    ir = {None: "unknown", 0: "false", 1: "true"}[unit["picked"][0]["ir_mode"]]
    content.append({"type": "text", "text": f"ir_mode: {ir}"})
    params: dict[str, Any] = {
        "model": model, "max_tokens": MAX_TOKENS,
        "system": c.SYSTEM_BURST if burst else c.SYSTEM_SINGLE,
        "messages": [{"role": "user", "content": content}],
        "output_config": {"format": {"type": "json_schema", "schema": c.SCHEMA_BURST if burst else c.SCHEMA_SINGLE}}}
    if model.startswith("claude-haiku-5-5"):
        # Haiku 5.5 thinks inside max_tokens and was cut off at 300 (2 of 4, 2026-12-26). It accepts
        # thinking off; Sonnet 5.6 rejects that, so MAX_TOKENS leaves room for it.
        params["thinking"] = {"type": "disabled"}
    return {"custom_id": unit["custom_id"], "params": params}


# ---------------------------------------------------------------- results


def _check(d: Any, burst: bool) -> dict:
    """The answer with its limits applied, or BadResult."""
    if not isinstance(d, dict):
        raise BadResult("not an object")
    if not isinstance(d.get("dog_visible"), bool):
        raise BadResult("dog_visible")
    if d.get("owner_word") not in c.OWNER_WORDS:
        raise BadResult(f"owner_word {d.get('owner_word')!r}")
    signals = d.get("signals")
    if not isinstance(signals, list) or any(s not in c.SIGNALS for s in signals):
        raise BadResult(f"signals {signals!r}")
    conf = d.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)):
        raise BadResult("confidence")
    if not isinstance(d.get("note"), str):
        raise BadResult("note")
    out = {"dog_visible": d["dog_visible"], "owner_word": d["owner_word"], "signals": list(dict.fromkeys(signals)),
           "confidence": max(0.0, min(1.0, float(conf))), "note": d["note"][:c.NOTE_MAX_CHARS]}
    if not burst:
        if d.get("posture") not in c.POSTURES:
            raise BadResult(f"posture {d.get('posture')!r}")
        if isinstance(d.get("dog_count"), bool) or not isinstance(d.get("dog_count"), int):
            raise BadResult("dog_count")
        return {**out, "posture": d["posture"], "dog_count": max(0, d["dog_count"])}
    if not isinstance(d.get("action"), str) or not isinstance(d.get("frames"), list):
        raise BadResult("action or frames")
    frames = {}
    for f in d["frames"]:
        if not isinstance(f, dict) or f.get("posture") not in c.POSTURES:
            raise BadResult(f"frame {f!r}")
        frames[f.get("burst_seq")] = f["posture"]
    return {**out, "action": d["action"][:c.ACTION_MAX_CHARS], "frames": frames}


def store_message(unit: dict, model: str, message: Any, set_state: bool = True) -> None:
    """Store one succeeded result, all of it or (BadResult) nothing."""
    from app.database import db_connection
    from frame_feed import store
    if getattr(message, "stop_reason", None) not in ("end_turn", None):
        raise BadResult(f"stop_reason {message.stop_reason}")
    text = next((b.text for b in message.content if b.type == "text"), None)
    try:
        a = _check(json.loads(text or ""), bool(unit["burst_id"]))
    except ValueError as e:
        raise BadResult(f"not JSON: {e}") from e
    common = {k: a[k] for k in ("dog_visible", "signals", "owner_word", "confidence", "note")}
    if unit["burst_id"]:
        missing = [s["burst_seq"] for s in unit["picked"] if s["burst_seq"] not in a["frames"]]
        if missing:
            raise BadResult(f"no entry for frames {missing}")
    with db_connection() as conn:
        for s in unit["picked"]:
            extra = {"posture": a["frames"][s["burst_seq"]], "dog_count": 1} if unit["burst_id"] else \
                {"posture": a["posture"], "dog_count": a["dog_count"]}
            store.insert_frame_label(conn, s["sample_id"], "claude", model=model, **extra, **common)
        if unit["burst_id"]:
            store.insert_burst_label(conn, unit["burst_id"], "claude", model=model, action=a["action"],
                                     owner_word=a["owner_word"], signals=a["signals"], confidence=a["confidence"],
                                     note=a["note"])
        if set_state:
            picked = {s["sample_id"] for s in unit["picked"]}
            conn.executemany("UPDATE frame_sample SET label_state = ? WHERE sample_id = ?",
                             [("labeled" if s["sample_id"] in picked else "skipped", s["sample_id"])
                              for s in unit["samples"]])
        conn.commit()


def mark_failed(unit: dict) -> None:
    from app.database import db_connection
    with db_connection() as conn:
        conn.executemany(
            "UPDATE frame_sample SET label_attempts = label_attempts + 1, label_state = "
            "CASE WHEN label_attempts + 1 >= ? THEN 'failed' ELSE 'pending' END WHERE sample_id = ?",
            [(MAX_ATTEMPTS, s["sample_id"]) for s in unit["samples"]])
        conn.commit()


# ---------------------------------------------------------------- the run


class Run:
    def __init__(self, client: Any, model: str, set_state: bool):
        from app.services.dog_identity import uuid7
        from frame_feed import store
        self.client, self.model, self.set_state = client, model, set_state
        self.id, self.started, self.now = uuid7(), store.now_iso(), store.now_iso
        self.requests = self.ok = self.failed = self.tokens_in = self.tokens_out = 0
        self.batches: dict[str, dict[str, dict]] = {}   # batch id -> custom_id -> unit

    def save(self, finished: bool = False) -> None:
        from app.database import db_connection
        with db_connection() as conn:
            conn.execute("INSERT OR REPLACE INTO frame_label_run VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (self.id, self.started, self.now() if finished else None, self.model, self.requests, self.ok,
                          self.failed, self.tokens_in, self.tokens_out, json.dumps(list(self.batches))))
            conn.commit()

    def fail(self, unit: dict, why: str) -> None:
        self.failed += 1
        logger.warning(f"{unit['custom_id']}: {why}")
        if self.set_state:
            mark_failed(unit)

    def send(self, units: list[dict]) -> None:
        chunk: list[dict] = []
        members: dict[str, dict] = {}
        size = 0

        def flush() -> None:
            nonlocal chunk, members, size
            if chunk:
                batch = self.client.messages.batches.create(requests=chunk)
                self.batches[batch.id] = members
                self.requests += len(chunk)
                logger.info(f"batch {batch.id}: {len(chunk)} requests, {size / 1e6:.1f} MB")
                self.save()
            chunk, members, size = [], {}, 0

        for u in units:
            try:
                req = build_request(u, self.model)
            except OSError as e:
                self.fail(u, f"image not readable: {e}")
                continue
            n = len(json.dumps(req))
            if chunk and (len(chunk) >= BATCH_MAX_REQUESTS or size + n > BATCH_MAX_BYTES):
                flush()
            chunk.append(req)
            members[u["custom_id"]] = u
            size += n
        flush()

    def collect(self, batch_id: str, deadline: float) -> None:
        left = dict(self.batches[batch_id])
        while True:
            try:
                if self.client.messages.batches.retrieve(batch_id).processing_status == "ended":
                    break
            except Exception as e:   # a network problem must not lose a batch that is already paid for
                logger.warning(f"batch {batch_id}: poll failed: {type(e).__name__}: {e}")
            if time.time() >= deadline:
                for u in left.values():
                    self.fail(u, "batch not finished in 26 hours")
                return
            time.sleep(POLL_S)
        for r in self.client.messages.batches.results(batch_id):
            unit = left.pop(r.custom_id, None)
            if unit is None:
                continue
            if r.result.type != "succeeded":
                error = getattr(getattr(r.result, "error", None), "error", None)
                self.fail(unit, f"{r.result.type} {getattr(error, 'message', '')}".strip())
                continue
            usage = r.result.message.usage
            self.tokens_in += usage.input_tokens
            self.tokens_out += usage.output_tokens
            try:
                store_message(unit, self.model, r.result.message, self.set_state)
                self.ok += 1
            except BadResult as e:
                self.fail(unit, f"bad result: {e}")
        for u in left.values():
            self.fail(u, "no result in the batch")
        self.save()


def run(client: Any, model: str, limit: int, only_ruler: bool = False) -> Optional[Run]:
    from frame_feed import store
    store.init_tables()
    limit = max(0, min(limit, c.FF_LABEL_MAX_REQUESTS_PER_RUN))
    units = ruler_units(model, limit) if only_ruler else pending_units(limit)
    if not units:
        logger.info("nothing to label")
        return None
    r = Run(client, model, set_state=not only_ruler)
    r.save()
    deadline = time.time() + BATCH_MAX_WAIT_S
    try:
        r.send(units)
    finally:   # collect what was sent even if a later batch could not be created
        try:
            for batch_id in list(r.batches):
                r.collect(batch_id, deadline)
        finally:
            r.save(finished=True)
    logger.info(f"run {r.id} done: model={model} requests={r.requests} ok={r.ok} failed={r.failed} "
                f"input_tokens={r.tokens_in} output_tokens={r.tokens_out}")
    return r


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="python -m frame_feed.label_job", description="Label new frame samples.")
    p.add_argument("--limit", type=int, default=c.FF_LABEL_MAX_REQUESTS_PER_RUN, metavar="N")
    p.add_argument("--model", default=None)
    p.add_argument("--only-ruler", action="store_true")
    a = p.parse_args(argv)
    s = get_settings()
    # Both checks come before anything opens the database.
    if not s.frame_feed_enabled:
        logger.info("FRAME_FEED_ENABLED is 0: nothing done")
        return 0
    if not api_key():
        logger.error("no Claude API key (FRAME_LABEL_ANTHROPIC_API_KEY or ANTHROPIC_API_KEY): nothing done")
        return 0
    from app.database import DB_PATH
    with open(DB_PATH.with_name("frame_label_job.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.error("another label job is running: nothing done")
            return 0
        import anthropic
        run(anthropic.Anthropic(api_key=api_key(), max_retries=5), a.model or s.frame_label_model, a.limit, a.only_ruler)
    return 0


if __name__ == "__main__":
    sys.exit(main())
