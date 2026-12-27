"""Speech-to-text via the OpenAI transcription endpoint (owner's choice, 2026-11-05).

The uploaded utterance is held in memory only: it is sent for transcription and
discarded. Nothing is written to disk and nothing serves human audio back out.
"""
from __future__ import annotations

import logging
import re

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


# From noise the model invents short words in random languages (German, Japanese, Korean: 2026-12-27),
# and "language" does not stop it. Its own confidence does: average token logprob of real speech, also
# faint and noisy, was -0.44 or better, of invented words -1.3 or worse.
MIN_AVG_LOGPROB = -0.9


class STTError(Exception):
    pass


async def transcribe(wav_bytes: bytes, filename: str = "utterance.wav", content_type: str = "audio/wav") -> str:
    """The words heard, or "" for silence and noise."""
    s = get_settings()
    if not s.openai_api_key:
        raise STTError("OPENAI_API_KEY not configured")
    files = {"file": (filename, wav_bytes, content_type)}
    data = {"model": s.openai_stt_model, "language": "en", "response_format": "json", "include[]": "logprobs"}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {s.openai_api_key}"},
                files=files, data=data,
            )
    except httpx.HTTPError as e:
        raise STTError(f"transcription request failed: {e}") from e
    if resp.status_code != 200:
        raise STTError(f"transcription HTTP {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    text = (body.get("text") or "").strip()
    probs = [t["logprob"] for t in body.get("logprobs") or [] if isinstance(t.get("logprob"), (int, float))]
    confidence = sum(probs) / len(probs) if probs else 0.0
    if text and (confidence < MIN_AVG_LOGPROB or not re.search(r"[A-Za-z0-9]", text)):
        logger.info(f"[STT] {len(wav_bytes)} bytes -> noise (confidence {confidence:.2f}), ignored")
        return ""
    logger.info(f"[STT] {len(wav_bytes)} bytes -> {len(text)} chars")
    return text
