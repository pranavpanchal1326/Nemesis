#!/usr/bin/env python3
"""Can the worker-ml image do the things only it can do?

The suite runs in every image but this one, and the ``ml`` extra is the one set
of dependencies that is not locked (``backend/Dockerfile`` says why). Together
those meant a rebuild could pick up a release that broke the image, and nothing
would notice until a citizen did: PyAV 19 removed an argument faster-whisper
still passes, and from that day a freshly built worker could not read a single
voice note. It said so only in a log line.

So CI builds the image and runs this in it. Weights are not its business —
``scripts/fetch_models.py`` fetches those and executes each one — which is why it
needs no network and takes seconds. It asks two things: does every library the
worker loads lazily actually load, and does a clip of each type we accept decode.

    docker run --rm --network none <image> python scripts/check_ml_image.py
"""

from __future__ import annotations

import ctypes
import importlib
import io
import sys
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: Everything the worker imports inside a function, where an import that cannot
#: succeed is found by the first complaint rather than at start-up.
LIBRARIES = (
    "torch",
    "open_clip",
    "faster_whisper",
    "sentence_transformers",
    "sklearn",
    "skimage",
    "mediapipe",
)

#: One clip per entry in ``IngestSettings.allowed_audio_types``. The last is
#: already what Whisper reads, so it takes the path where nothing is resampled.
CLIPS = (
    ("webm", "libopus", 48_000),
    ("ogg", "libopus", 48_000),
    ("mp4", "aac", 44_100),
    ("mp3", "libmp3lame", 44_100),
    ("wav", "pcm_s16le", 16_000),
)
SECONDS = 2


def _library(name: str) -> str:
    return str(getattr(importlib.import_module(name), "__version__", "loaded"))


def _mediapipe_runtime() -> str:
    """Load MediaPipe's native half, which importing it does not.

    It links a GPU delegate even for CPU inference, so an image without libEGL
    imports cleanly and fails on the first face.
    """
    package = importlib.import_module("mediapipe").__file__
    libraries = sorted(Path(package or "").parent.rglob("libmediapipe*.so"))
    if not libraries:
        raise FileNotFoundError("no libmediapipe*.so in the mediapipe package")
    for library in libraries:
        ctypes.CDLL(str(library))
    return ", ".join(library.name for library in libraries)


def _clip(container: str, codec: str, rate: int) -> bytes:
    """Two seconds of a tone, encoded the way a phone would send it."""
    import av
    import numpy as np

    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format=container) as output:
        stream = output.add_stream(codec, rate=rate)
        stream.layout = "mono"
        ticks = np.arange(rate * SECONDS) / rate
        tone = (np.sin(2 * np.pi * 220 * ticks) * 12_000).astype(np.int16)
        size = rate // 50
        for start in range(0, len(tone), size):
            frame = av.AudioFrame.from_ndarray(
                tone[start : start + size][None, :], format="s16", layout="mono"
            )
            frame.sample_rate = rate
            frame.pts = start
            frame.time_base = Fraction(1, rate)
            output.mux(stream.encode(frame))
        output.mux(stream.encode(None))
    return buffer.getvalue()


def _decodes(container: str, codec: str, rate: int) -> str:
    """Through the product's own decoder, judged on what Whisper would be given."""
    from nemesis.perception.backends import WHISPER_SAMPLE_RATE, decode_audio

    clip = _clip(container, codec, rate)
    start, ran_on = decode_audio(clip, at_most=0.5)
    if not ran_on or len(start) != WHISPER_SAMPLE_RATE // 2:
        raise ValueError(f"asked for 0.5 s, got {len(start)} samples and ran_on={ran_on}")

    samples, ran_on = decode_audio(clip, at_most=SECONDS)
    if ran_on:
        raise ValueError("a clip of exactly the limit was called cut short")
    seconds = len(samples) / WHISPER_SAMPLE_RATE
    peak = float(abs(samples).max()) if len(samples) else 0.0
    if samples.dtype != "float32":
        raise ValueError(f"Whisper reads float32, not {samples.dtype}")
    if abs(seconds - SECONDS) > 0.2:
        raise ValueError(f"{seconds:.2f} s came back from a {SECONDS} s clip")
    if not 0.2 < peak <= 1.0:
        raise ValueError(f"the tone came back at a peak of {peak:.3f}")
    return f"{seconds:.2f} s, peak {peak:.2f}, and stops when told to"


def main() -> int:
    checks: list[tuple[str, Callable[[], str]]] = [
        *((f"import {name}", lambda name=name: _library(name)) for name in LIBRARIES),
        ("mediapipe runtime", _mediapipe_runtime),
        *(
            (f"decode {container}/{codec}", lambda clip=(container, codec, rate): _decodes(*clip))
            for container, codec, rate in CLIPS
        ),
    ]
    failures = 0
    for name, check in checks:
        try:
            print(f"[ OK ] {name}: {check()}", flush=True)
        except Exception as exc:
            failures += 1
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}", flush=True)
    print(f"ml image: {len(checks) - failures} of {len(checks)} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
