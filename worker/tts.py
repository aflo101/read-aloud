"""Shared Kokoro TTS synthesis — used by both the local app and the cloud worker."""
import io
import logging

import numpy as np
import soundfile as sf
from kokoro import KPipeline

SAMPLE_RATE = 24000
log = logging.getLogger("read-aloud.tts")

_pipelines: dict[str, KPipeline] = {}


def get_pipeline(voice: str) -> KPipeline:
    lang_code = voice[0] if voice else "a"
    pipe = _pipelines.get(lang_code)
    if pipe is None:
        log.info("loading Kokoro pipeline for lang_code=%s", lang_code)
        pipe = KPipeline(lang_code=lang_code)
        _pipelines[lang_code] = pipe
    return pipe


def synthesize(text: str, voice: str, on_progress=None) -> tuple[bytes, float]:
    """text -> (mp3_bytes, duration_seconds). on_progress(percent) per segment."""
    pipe = get_pipeline(voice)
    total = max(len(text), 1)
    done = 0
    chunks = []
    for graphemes, _phonemes, audio in pipe(text, voice=voice):
        chunks.append(audio)
        done += len(graphemes)
        if on_progress is not None:
            on_progress(min(99, int(done / total * 100)))
    if not chunks:
        raise RuntimeError("TTS produced no audio")
    full = np.concatenate(chunks)
    duration = len(full) / SAMPLE_RATE
    buf = io.BytesIO()
    sf.write(buf, full, SAMPLE_RATE, format="MP3")
    return buf.getvalue(), duration
