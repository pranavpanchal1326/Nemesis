"""§22.1: a face as wide as we promise is found, wherever in the picture it is.

No model runs here. What is under test is the arithmetic that decides where a
model looks, so the model is replaced by its one measured limitation: it finds a
face that is wholly in front of it and fills an eighth of the long edge, and
nothing else. Whether the real one behaves like that is measured, not assumed;
the numbers are in ``docs/MODELS.md``.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nemesis.trust.detectors import FaceBox
from nemesis.trust.tiling import FACE_SHARE, TiledFaceDetector, windows

PROMISE = 20

#: One byte that is a face, and one that is not.
FACE, STREET = 255, 0


def _picture(width: int, height: int, faces: Sequence[FaceBox]) -> bytes:
    """A dark street with bright squares for faces, as packed RGB."""
    rows = [bytearray([STREET]) * (width * 3) for _ in range(height)]
    for face in faces:
        for row in rows[face.y : face.y + face.height]:
            row[face.x * 3 : (face.x + face.width) * 3] = bytes([FACE]) * (face.width * 3)
    return b"".join(rows)


class _ShortSighted:
    """Sees one bright square, if it is whole and fills its eighth."""

    detector_id = "short-sighted@1"

    def detect(self, *, width: int, height: int, rgb: bytes) -> Sequence[FaceBox]:
        first = rgb.find(FACE)
        if first < 0:
            return ()
        last = rgb.rfind(FACE)
        left, top = first // 3 % width, first // 3 // width
        right, bottom = last // 3 % width + 1, last // 3 // width + 1
        cut_off = left == 0 or top == 0 or right == width or bottom == height
        if cut_off or (right - left) * FACE_SHARE < max(width, height):
            return ()
        return (FaceBox(x=left, y=top, width=right - left, height=bottom - top, confidence=0.9),)


def _square(x: int, y: int, edge: int) -> FaceBox:
    """A face, as the stand-in would report it if it saw all of it."""
    return FaceBox(x=x, y=y, width=edge, height=edge, confidence=0.9)


def test_the_gap_this_closes() -> None:
    """The same face, in the same photograph, with and without looking closely."""
    face = _square(700, 500, 60)
    rgb = _picture(1600, 1200, [face])

    assert _ShortSighted().detect(width=1600, height=1200, rgb=rgb) == ()
    tiled = TiledFaceDetector(_ShortSighted(), min_face_pixels=PROMISE)
    assert tiled.detect(width=1600, height=1200, rgb=rgb) == (face,)


@settings(max_examples=60, deadline=None)
@given(data=st.data())
def test_no_face_is_too_small_or_badly_placed(data: st.DataObject) -> None:
    """Any size from the promise up, anywhere, in any ordinary shape of picture.

    Found means all of it, in one box. What is outside the box is not blurred.
    """
    width = data.draw(st.integers(200, 900), label="width")
    height = data.draw(st.integers(max(200, width // 2), min(900, width * 2)), label="height")
    edge = data.draw(st.integers(PROMISE, min(width, height) // 4), label="face")
    x = data.draw(st.integers(1, width - edge - 1), label="x")
    y = data.draw(st.integers(1, height - edge - 1), label="y")
    face = _square(x, y, edge)

    detector = TiledFaceDetector(_EdgeTolerant(), min_face_pixels=PROMISE)
    found = detector.detect(width=width, height=height, rgb=_picture(width, height, [face]))

    assert found == (face,)


def test_a_window_that_cuts_a_face_does_not_decide_how_much_is_blurred() -> None:
    """The first window to see this one holds 35 of its 60 pixels each way.

    That is a third of the face, and the stand-in is as sure of it as it is of the
    whole. The first version of this kept that view and dropped the others.
    """
    face = _square(125, 125, 60)
    tiled = TiledFaceDetector(_EdgeTolerant(), min_face_pixels=PROMISE)
    assert tiled.detect(width=800, height=600, rgb=_picture(800, 600, [face])) == (face,)


class _EdgeTolerant(_ShortSighted):
    """Also accepts what a window's corner has left of a face, and reports only that."""

    def detect(self, *, width: int, height: int, rgb: bytes) -> Sequence[FaceBox]:
        first = rgb.find(FACE)
        if first < 0:
            return ()
        last = rgb.rfind(FACE)
        left, top = first // 3 % width, first // 3 // width
        right, bottom = last // 3 % width + 1, last // 3 // width + 1
        whole = right - left == bottom - top
        if not whole or (right - left) * FACE_SHARE < max(width, height):
            return ()
        return (FaceBox(x=left, y=top, width=right - left, height=bottom - top, confidence=0.9),)


def test_one_face_is_one_box_however_many_windows_hold_it() -> None:
    """``faces_detected`` is written into the log, so it has to be a count of faces."""
    tiled = TiledFaceDetector(_ShortSighted(), min_face_pixels=PROMISE)
    found = tiled.detect(width=800, height=600, rgb=_picture(800, 600, [_square(300, 300, 40)]))
    assert len(found) == 1


class _SeesFacesInGravel:
    """Reports a face in windows of one size, and never from another distance."""

    detector_id = "gravel@1"

    def detect(self, *, width: int, height: int, rgb: bytes) -> Sequence[FaceBox]:
        if width != PROMISE * FACE_SHARE or height != width:
            return ()
        return (FaceBox(x=40, y=40, width=30, height=30, confidence=0.99),)


def test_a_face_that_vanishes_on_a_second_look_was_gravel() -> None:
    """However sure the model was of it the first time."""
    tiled = TiledFaceDetector(_SeesFacesInGravel(), min_face_pixels=PROMISE)
    assert tiled.detect(width=800, height=600, rgb=_picture(800, 600, [])) == ()


class _OnlyTheWholeFrame:
    """Reports these for the whole picture, and nothing for any part of it."""

    detector_id = "whole@1"

    def __init__(self, *faces: FaceBox) -> None:
        self._faces = faces

    def detect(self, *, width: int, height: int, rgb: bytes) -> Sequence[FaceBox]:
        return self._faces if (width, height) == (800, 600) else ()


def _found_at_once(*faces: FaceBox) -> Sequence[FaceBox]:
    tiled = TiledFaceDetector(_OnlyTheWholeFrame(*faces), min_face_pixels=PROMISE)
    return tiled.detect(width=800, height=600, rgb=_picture(800, 600, []))


def test_what_the_whole_frame_shows_is_never_put_to_a_second_look() -> None:
    """The second look exists to reject, and §22.1 would rather over-blur.

    A face large enough to see at once was found before this existed. Nothing here
    may lose it.
    """
    assert _found_at_once(_square(100, 100, 200)) == (_square(100, 100, 200),)


def test_a_loose_box_and_a_tight_one_are_the_same_face() -> None:
    """What the real model says of one 60-pixel face, from far off and from near."""
    loose, tight = _square(270, 270, 120), _square(300, 300, 60)
    assert _found_at_once(tight, loose) == (loose,)


def test_a_face_only_partly_behind_another_is_still_blurred() -> None:
    """Left out only if *all* of its blur is inside the other's. Here a strip is not."""
    front, behind = _square(100, 100, 200), _square(290, 100, 60)
    assert _found_at_once(front, behind) == (front, behind)


@pytest.mark.parametrize(
    ("width", "height", "at_most"), [(1600, 1200, 220), (4096, 3072, 1300), (4096, 4096, 1700)]
)
def test_the_work_for_the_largest_picture_is_bounded(width: int, height: int, at_most: int) -> None:
    """Each window costs about 3 ms, and one upload must not hold a worker for long."""
    assert len(list(windows(width, height, min_face=PROMISE))) <= at_most


def test_every_window_is_inside_the_picture() -> None:
    for window in windows(1237, 731, min_face=PROMISE):
        assert window.x >= 0 and window.x + window.width <= 1237
        assert window.y >= 0 and window.y + window.height <= 731


def test_the_stored_id_says_which_photographs_had_the_closer_look() -> None:
    detector = TiledFaceDetector(_ShortSighted(), min_face_pixels=PROMISE)
    assert detector.detector_id == "short-sighted@1+tiled:20px"
