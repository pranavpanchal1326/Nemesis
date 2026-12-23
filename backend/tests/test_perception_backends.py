"""The half of ``perception.backends`` that can be tested without the models.

None of the libraries those adapters wrap are in the image the suite runs in, so
what is asserted here is the shape of the hand-off and not the inference. The
real decode runs in CI against the real image: ``scripts/check_ml_image.py``.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nemesis.config import get_settings
from nemesis.perception import backends
from nemesis.trust.redaction import RedactedStore, redact_image
from tests.trust_fixtures import UPRIGHT, FixedDetector, as_taken, signpost, way_up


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


class _Clip:
    """Stands where both halves of CLIP do, and keeps the picture it was shown."""

    def __init__(self) -> None:
        self.shown: Any = None

    def preprocess(self, image: Any) -> Any:
        self.shown = image.copy()
        return SimpleNamespace(unsqueeze=lambda _: self)

    def encode_image(self, _: Any) -> list[Any]:
        return [SimpleNamespace(tolist=lambda: [3.0, 4.0])]


@pytest.mark.parametrize("redacted", [True, False])
def test_clip_is_shown_a_portrait_photograph_the_right_way_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, redacted: bool
) -> None:
    """Both photographs it is ever given.

    The pipeline sends the redacted copy, where the tag is already gone and only
    the pixels can be right. ``nem f1`` sends files straight off the disk, tag
    and all, and a score measured on sideways photographs would describe a
    classifier nobody runs.
    """
    photograph = as_taken(signpost())
    if redacted:
        store = RedactedStore(tmp_path)
        result = redact_image(photograph, store=store, detector=FixedDetector([]))
        photograph = store.resolve(result.uri).read_bytes()

    clip = _Clip()
    encoder = backends.OpenClipEncoder(
        model_name="ViT-B-32", pretrained="test", cache_dir=tmp_path, dimensions=2, threads=1
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(no_grad=nullcontext))
    monkeypatch.setattr(encoder, "_ensure", lambda: (clip, clip.preprocess, None))

    assert encoder.encode_image(photograph) == pytest.approx((0.6, 0.8))
    assert way_up(clip.shown) == UPRIGHT
