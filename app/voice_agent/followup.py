"""Follow-up questions after a greeting (2026-12-26).

A greeting's play_sound carries `listen_after` {conversation_id, seconds, turns_left}. The robot plays
the clip, opens its microphone for that long and, if it hears speech, posts it to /agent/utterance with
that conversation_id. Each answer says whether to listen again (`listen_again`, `turns_left`). It ends on
silence, on a goodbye, after MAX_TURNS answers, or when the conversation is too old.

Kept in memory only: after an agent restart an unknown id is answered once, without listening again.
"""
from __future__ import annotations

import re
import secrets
import time
from typing import Optional

LISTEN_S = 8
MAX_TURNS = 5
TTL_S = 600
GOODBYE_TEXT = "Okay, I'm here if you need me."
_GOODBYE = re.compile(r"(no|nope|nah|no thanks|no thank you|thanks|thank you|that's all|that is all|that's it|"
                      r"nothing|nothing else|i'm good|we're good|all good|stop|stop listening|goodbye|bye|bye bye|"
                      r"good night)( (thanks|thank you|bye|for now|wim ?z))*")
_open: dict[str, dict] = {}


def start(user_id: str, device_id: str) -> dict:
    """Open a conversation (replacing the robot's previous one); returns the `listen_after` object."""
    now = time.time()
    for cid in [c for c, v in _open.items() if v["device_id"] == device_id or now - v["at"] > TTL_S]:
        del _open[cid]
    cid = secrets.token_urlsafe(12)
    _open[cid] = {"user_id": user_id, "device_id": device_id, "at": now, "turns": 0}
    return {"conversation_id": cid, "seconds": LISTEN_S, "turns_left": MAX_TURNS}


def close(conversation_id: str) -> None:
    _open.pop(conversation_id, None)


def take_turn(conversation_id: str, user_id: str, device_id: Optional[str]) -> int:
    """Count one answered question; returns how many more are allowed (0 = do not listen again)."""
    conv = _open.get(conversation_id)
    if not conv or conv["user_id"] != user_id or conv["device_id"] != device_id:
        return 0
    conv["turns"] += 1
    left = MAX_TURNS - conv["turns"]
    if left <= 0 or time.time() - conv["at"] > TTL_S:
        close(conversation_id)
        return 0
    return left


def is_goodbye(text: str) -> bool:
    words = " ".join(re.sub(r"[^a-z' ]", " ", text.lower().replace("\u2019", "'")).split())
    return bool(_GOODBYE.fullmatch(words))
