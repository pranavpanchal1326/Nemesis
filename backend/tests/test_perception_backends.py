"""The half of ``perception.backends`` that can be tested without the models.

None of the libraries those adapters wrap are in the image the suite runs in, so
what is asserted here is the shape of the hand-off and not the inference. The
real decode runs in CI against the real image: ``scripts/check_ml_image.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nemesis.config import get_settings
from nemesis.perception import backends


class _Whisper:
    """Records what it was handed, and hears one phrase in it."""

    def __init__(self) -> None:
        self.heard: Any = None

    def transcribe(self, audio: Any, **_: Any) -> tuple[Iterator[Any], Any]:
        self.heard = audio
        segments = iter([SimpleNamespace(text=" रस्त्यावर "), SimpleNamespace(text="खड्डा ")])
        return segments, SimpleNamespace(language="mr", language_probability=0.91, duration=1.5)


@pytest.mark.parametrize("ran_on", [False, True])
def test_whisper_is_handed_samples_and_never_the_clip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ran_on: bool
) -> None:
    """faster-whisper will open a clip itself if given one, and that is the bug.

    Its decoder passes PyAV an argument PyAV 19 removed, so handing it the
    bytes back would silence every voice note again — in production only, because
    the stage treats a failed transcription as a degraded report and carries on.

    The limit goes to the decoder, which is the only place it saves anything, and
    whether it was reached comes back on the transcript.
    """
    samples = object()
    decoded: list[tuple[bytes, float]] = []

    def decode(data: bytes, *, at_most: float) -> tuple[object, bool]:
        decoded.append((data, at_most))
        return samples, ran_on

    whisper = _Whisper()
    transcriber = backends.WhisperTranscriber(
        model_name="small", compute_type="int8", cache_dir=tmp_path
    )
    monkeypatch.setattr(backends, "decode_audio", decode)
    monkeypatch.setattr(transcriber, "_ensure", lambda: whisper)

    transcript = transcriber.transcribe(b"a voice note", locales=["mr-IN", "en"])

    assert decoded == [(b"a voice note", get_settings().perception.max_audio_seconds)]
    assert whisper.heard is samples
    assert transcript.text == "रस्त्यावर खड्डा"
    assert (transcript.language, transcript.language_confidence) == ("mr-IN", 0.91)
    assert transcript.duration_seconds == 1.5
    assert transcript.cut_short is ran_on
