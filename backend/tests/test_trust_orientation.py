"""Which way up a photograph is — the one rule every decoder here shares.

Asserted on its own because four modules lean on it, and because the failure is
quiet: a photograph on its side decodes, hashes, compares and classifies without
an error anywhere, and is wrong in all four.
"""

from __future__ import annotations

import io
import struct

import pytest
from PIL import Image, ImageOps

from nemesis.trust.orientation import upright
from tests.trust_fixtures import UPRIGHT, as_taken, signpost, way_up


@pytest.mark.parametrize("orientation", range(2, 9))
def test_every_way_a_camera_can_be_held_comes_out_upright(orientation: int) -> None:
    """All seven, mirrored ones included: the tag is a closed list, not a habit.

    Pillow's own reading is asserted alongside as the second opinion. The
    fixture and the code under test were written by the same hand, and two
    matching mistakes would pass a test that only compared them to each other.
    """
    with Image.open(io.BytesIO(as_taken(signpost(), orientation=orientation))) as image:
        assert way_up(image) != UPRIGHT, "the fixture is already upright; nothing is proven"
        assert way_up(ImageOps.exif_transpose(image)) == UPRIGHT

        turned = upright(image)

        assert way_up(turned) == UPRIGHT
        assert turned.size == (300, 400)


@pytest.mark.parametrize("orientation", [1, 0, 9])
def test_a_photograph_with_nothing_to_turn_is_handed_straight_back(orientation: int) -> None:
    """The same object, not a copy of it.

    Most photographs need nothing doing, and a copy of a 12-megapixel frame is
    48 MB on a worker that has a ceiling. 0 and 9 are values no camera writes.
    """
    with Image.open(io.BytesIO(as_taken(signpost(), orientation=orientation))) as image:
        assert upright(image) is image
    with Image.open(io.BytesIO(signpost())) as untagged:
        assert upright(untagged) is untagged


def test_a_photograph_is_never_turned_twice() -> None:
    """The note goes once it has been acted on, so asking again changes nothing."""
    with Image.open(io.BytesIO(as_taken(signpost()))) as image:
        assert way_up(upright(upright(image))) == UPRIGHT


def test_one_malformed_tag_does_not_cost_a_photograph_its_way_up() -> None:
    """Why this reads one tag instead of calling ``ImageOps.exif_transpose``.

    That function writes the whole EXIF block back out once it has turned the
    picture, so a tag it cannot serialise, here an image width sent as text,
    raises out of a call that had already done its job.
    """
    source = _with_a_width_sent_as_text()
    with Image.open(io.BytesIO(source)) as image, pytest.raises(struct.error):
        ImageOps.exif_transpose(image)
    with Image.open(io.BytesIO(source)) as image:
        assert upright(image).size == (300, 400)


def test_metadata_nobody_can_read_leaves_the_photograph_as_it_came() -> None:
    """Unreadable means untagged. It is never a reason to lose the report."""
    with Image.open(io.BytesIO(signpost())) as image:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", exif=b"Exif\x00\x00not a TIFF header")

    with Image.open(io.BytesIO(buffer.getvalue())) as image:
        assert upright(image) is image


def _with_a_width_sent_as_text() -> bytes:
    """A portrait JPEG whose orientation reads perfectly and whose width does not.

    Assembled by hand because Pillow refuses to write it, which is the point.
    """
    width = struct.pack(">HHI4s", 0x0100, 2, 4, b"abc\x00")
    orientation = struct.pack(">HHIHH", 0x0112, 3, 1, 6, 0)
    header = b"MM\x00*" + struct.pack(">I", 8)
    directory = struct.pack(">H", 2) + width + orientation + struct.pack(">I", 0)
    payload = b"Exif\x00\x00" + header + directory

    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), (90, 90, 90)).save(buffer, format="JPEG")
    jpeg = buffer.getvalue()
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload + jpeg[2:]
