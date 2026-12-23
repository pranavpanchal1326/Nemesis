"""Finding the faces a detector is too short-sighted to see in one look.

**The limit is a share of the picture, not a number of pixels.** BlazeFace
short-range scales whatever it is handed to 128 by 128, so a face has to fill
about an eighth of the long edge to survive that. Phase 9 measured the limit in a
640-pixel frame, where an eighth is 80 pixels, and it was written down as "80
pixels". In the 4032-pixel photograph a phone takes it is 444, which is somebody
standing in front of the camera. Every bystander behind them was kept unblurred.

So the picture is also looked at in overlapping windows, each small enough that
the faces in it fill their eighth. The model does not change.

**A window of gravel looks like a face surprisingly often**, and gravel is what
these photographs are of. So a face found in a window is looked at twice more, at
two other distances, and kept only if it is still there. On bare gravel, brick and
grass that took the false ones from twenty to none at 2048 pixels wide and from 139
to 49 at 4032, and lost no real one. The 49 are all gravel. Two looks more would
have left 28, but each is another chance to drop a real face, and §22.1 would
rather we blurred a stone.

Nothing here knows which model it is driving, or needs it installed: this is
arithmetic over a ``FaceDetector``, which is what lets the suite test it.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from typing import Final, NamedTuple

from nemesis.trust.detectors import DETECTION_MARGIN_FRACTION, FaceBox, FaceDetector

#: A face is found once it fills one part in this many of the long edge. Measured
#: at 11% in frames from 640 to 4032 pixels wide, and taken as an eighth.
FACE_SHARE: Final = 8

#: How far apart the second looks stand, in widths of the face.
SECOND_LOOKS: Final = (2.2, 4.0)

#: Two boxes overlapping by this much are one face. Loose on purpose: the same
#: face comes back a few pixels different from every window that holds it.
SAME_FACE: Final = 0.3

#: Below this a window has too little in it for the model to say anything.
SMALLEST_LOOK: Final = 32


class Window(NamedTuple):
    """Part of a picture, in its pixels, origin top-left."""

    x: int
    y: int
    width: int
    height: int


def windows(width: int, height: int, *, min_face: int) -> Iterator[Window]:
    """Every window to look through so that no face of ``min_face`` is missed.

    A window sees faces from an eighth of its edge. Neighbours overlap by a
    quarter of it, so a face up to a quarter is whole in at least one of them,
    and the next size up is twice as large and starts where that leaves off.

    The short edge itself comes last, overlapping by half. On a panorama it is
    what sees the faces between the largest window and the whole frame.
    """
    short = min(width, height)
    edge = min_face * FACE_SHARE
    while edge < short:
        yield from _grid(width, height, edge=edge, step=edge - edge // 4)
        edge *= 2
    if width != height:
        yield from _grid(width, height, edge=short, step=max(1, short // 2))


def _grid(width: int, height: int, *, edge: int, step: int) -> Iterator[Window]:
    for y in _offsets(height, edge, step):
        for x in _offsets(width, edge, step):
            yield Window(x, y, edge, edge)


def _offsets(length: int, edge: int, step: int) -> list[int]:
    """Where windows start along one side, the last flush with the far end."""
    last = length - edge
    return [*range(0, last, step), last]


def overlap(one: FaceBox, other: FaceBox) -> float:
    """Intersection over union."""
    width = min(one.x + one.width, other.x + other.width) - max(one.x, other.x)
    height = min(one.y + one.height, other.y + other.height) - max(one.y, other.y)
    if width <= 0 or height <= 0:
        return 0.0
    shared = width * height
    return shared / (one.width * one.height + other.width * other.height - shared)


def _is_among(box: FaceBox, others: Iterable[FaceBox]) -> bool:
    return any(overlap(box, other) >= SAME_FACE for other in others)


def _spanning(views: Sequence[FaceBox]) -> FaceBox:
    """The box that holds all of these, as sure as the first."""
    left, top = min(view.x for view in views), min(view.y for view in views)
    return FaceBox(
        x=left,
        y=top,
        width=max(view.x + view.width for view in views) - left,
        height=max(view.y + view.height for view in views) - top,
        confidence=views[0].confidence,
    )


def _one_each(faces: Iterable[FaceBox], *, width: int, height: int) -> tuple[FaceBox, ...]:
    """Without the boxes whose blur is already inside a larger one's.

    From far enough off the model sees a face at twice its size, which overlaps
    the close view of it too little to be matched. Leaving out the inner box
    changes nothing that is blurred. It is the count in the log it puts right.
    """
    kept: list[tuple[FaceBox, FaceBox | None]] = []
    for face in sorted(faces, key=lambda face: face.width * face.height, reverse=True):
        blur = face.expanded(DETECTION_MARGIN_FRACTION, image_width=width, image_height=height)
        if blur is None or not any(_holds(larger, blur) for _, larger in kept if larger):
            kept.append((face, blur))
    return tuple(face for face, _ in kept)


def _holds(outer: FaceBox, inner: FaceBox) -> bool:
    return (
        outer.x <= inner.x
        and outer.y <= inner.y
        and outer.x + outer.width >= inner.x + inner.width
        and outer.y + outer.height >= inner.y + inner.height
    )


class TiledFaceDetector:
    """A ``FaceDetector`` that also looks closely.

    ``min_face_pixels`` is the promise: a face at least that wide, anywhere in the
    picture, is looked at in a window where the model can see it.
    """

    def __init__(self, detector: FaceDetector, *, min_face_pixels: int) -> None:
        self._detector = detector
        self._min_face = min_face_pixels

    @property
    def detector_id(self) -> str:
        """Names the promise as well as the model.

        This is what a stored photograph keeps, and it is how the ones redacted
        before this existed are found.
        """
        return f"{self._detector.detector_id}+tiled:{self._min_face}px"

    def detect(self, *, width: int, height: int, rgb: bytes) -> Sequence[FaceBox]:
        """The whole picture first, then the windows, each face reported once."""
        faces = list(self._detector.detect(width=width, height=height, rgb=rgb))
        picture = memoryview(rgb)

        candidates: list[FaceBox] = []
        for window in windows(width, height, min_face=self._min_face):
            candidates.extend(self._look(picture, width, window))

        # The surest view of each face goes first. A face the whole frame already
        # gave is not looked at again: it was large enough to be plain.
        for box in sorted(candidates, key=lambda box: box.confidence, reverse=True):
            if _is_among(box, faces):
                continue
            face = self._look_again(picture, width, height, box)
            if face is not None:
                faces.append(face)
        return _one_each(faces, width=width, height=height)

    def _look(self, picture: memoryview, frame_width: int, window: Window) -> list[FaceBox]:
        """Run the model on one window, and answer in the picture's own pixels."""
        row = frame_width * 3
        start, stop = window.x * 3, (window.x + window.width) * 3
        crop = b"".join(
            picture[line * row + start : line * row + stop]
            for line in range(window.y, window.y + window.height)
        )
        return [
            FaceBox(
                x=box.x + window.x,
                y=box.y + window.y,
                width=box.width,
                height=box.height,
                confidence=box.confidence,
            )
            for box in self._detector.detect(width=window.width, height=window.height, rgb=crop)
        ]

    def _look_again(
        self, picture: memoryview, width: int, height: int, box: FaceBox
    ) -> FaceBox | None:
        """The whole face, if it is still one from nearer and from further back.

        The window that found it may have cut it, and a cut view can be the surest
        there is. These two are centred on it with room to spare, and the box kept
        holds every view: what is outside it is not blurred.
        """
        views = [box]
        for distance in SECOND_LOOKS:
            edge = round(max(box.width, box.height) * distance)
            edge = min(max(edge, SMALLEST_LOOK), width, height)
            window = Window(
                x=min(max(0, box.x + box.width // 2 - edge // 2), width - edge),
                y=min(max(0, box.y + box.height // 2 - edge // 2), height - edge),
                width=edge,
                height=edge,
            )
            seen = [view for view in self._look(picture, width, window) if _is_among(view, [box])]
            if not seen:
                return None
            views += seen
        return _spanning(views)


__all__ = [
    "FACE_SHARE",
    "SECOND_LOOKS",
    "TiledFaceDetector",
    "Window",
    "overlap",
    "windows",
]
