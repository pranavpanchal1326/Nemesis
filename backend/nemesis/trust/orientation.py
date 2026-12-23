"""Which way up a photograph goes, settled right after it is decoded.

A phone does not turn the picture. It stores the pixels in the order its sensor
read them, notes in EXIF how to turn them, and leaves the turning to whoever
opens the file. Pillow does not do it unasked, so everything here that decodes a
photograph asks.

**Nothing fails when it is forgotten.** A photograph lying on its side decodes,
hashes, embeds and compares like any other, and each answer is wrong. The one
that mattered most was §21.2's: two pictures at different angles have no
structure in common, which is what a repair looks like, so an untouched road
passed as a finished one.

**The redacted copy is where it counts.** Redaction re-encodes from pixels and
keeps no metadata, so after it there is no note left to read. It turns the
picture first, and every later reader gets an upright one with nothing to undo.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from nemesis.observability.logging import get_logger

if TYPE_CHECKING:
    from PIL.Image import Image as Picture

log = get_logger(__name__)

#: EXIF ``Orientation``. 1 is already upright; 2 to 8 are the other seven ways.
_ORIENTATION: Final = 0x0112


def upright(image: Picture) -> Picture:
    """``image`` turned the way its EXIF says, or ``image`` itself if it need not be.

    Not ``ImageOps.exif_transpose``. That writes the whole EXIF block back out
    after turning the picture, and raises when some other tag will not
    serialise, so one malformed field would halt a report whose photograph is
    perfectly good. This reads one tag, and one it cannot read is treated as
    absent, which is how ``trust.exif.extract`` treats the rest of them.

    The tag survives ``convert``, so convert first: that turns the one greyscale
    channel a hash needs instead of three, and lets redaction close the original
    before the turned copy is made, which would otherwise be a third frame.
    """
    from PIL import Image  # a decode dependency, not an import-time one

    try:
        orientation = image.getexif().get(_ORIENTATION, 1)
    except Exception as exc:
        # Broad, and logged, for the reason ``trust.exif.extract`` gives.
        log.info(
            "orientation_unreadable",
            error_type=type(exc).__name__,
            note="the photograph is used the way up it was stored",
        )
        return image

    turn = {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }.get(orientation)
    if turn is None:
        return image

    turned = image.transpose(turn)
    # Pillow copies the metadata across. Left there, the note would be acted on
    # again by the next reader, and the picture turned twice.
    turned.info.clear()
    return turned


__all__ = ["upright"]
