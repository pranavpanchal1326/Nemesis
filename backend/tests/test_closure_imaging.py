"""§21.2's structural comparison — the measurements, held as tests.

**This file exists because ``nemesis/closure/imaging.py`` records numbers in
its docstrings, and a number in a docstring is a claim.** Two of them decided
the design:

1. A frame-wide mean SSIM does not separate a repair from an unchanged road at
   any threshold worth having, and a 4x4 grid minimum does.
2. ``MIN_REGION_WINDOWS`` has to be well below the window count a region holds,
   because a high floor refuses genuine repairs.

Both were measured before the module was written, and both are asserted here so
that neither can be reverted without a failing test. The assertions carry
tolerances, because the numbers come out of a JPEG encoder and a Pillow resize
and are not bit-exact across versions of either — but the tolerances are much
smaller than the gaps the design turns on, which is the property that matters.

No database and no stack: this is arithmetic over two byte strings, and it runs
on a laptop with nothing up.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from nemesis.closure import imaging
from nemesis.closure.errors import VerificationFailedError
from nemesis.closure.imaging import CANVAS, GRID, WINDOW, Comparison, compare, region_scores
from nemesis.closure.verification import judge
from nemesis.policy.documents import ClosurePolicy
from nemesis.trust.redaction import RedactedStore, redact_image
from tests.closure_fixtures import (
    HASH_ONLY_CHANGE,
    flat_photograph,
    recoded,
    street_photograph,
    turned,
    unreadable_photograph,
)
from tests.trust_fixtures import FixedDetector, as_taken

#: The closure policy's default, restated so the assertions below read as the
#: comparison an operator cares about rather than as bare arithmetic.
THRESHOLD = 0.90


def test_an_identical_render_round_trips_to_one() -> None:
    """The fixture's own property, asserted first because everything rests on it.

    If re-rendering the same photograph did not score 1.000, every pair in this
    file would look like a repair and the suite could not tell a filled pothole
    from a JPEG encoder. The first version of the fixture failed exactly this
    and scored 0.786 — see ``tests/closure_fixtures`` on why it draws smooth
    harmonics rather than per-pixel noise.
    """
    measured = compare(street_photograph(), street_photograph())

    assert measured.region_min == pytest.approx(1.0, abs=0.001)
    assert measured.frame_mean == pytest.approx(1.0, abs=0.001)
    assert measured.hamming_distance == 0


def test_the_frame_mean_cannot_separate_a_repair_and_the_region_minimum_can() -> None:
    """**The measurement the design is built on.**

    One pair, two ways of reducing it to a number, and only one of them answers
    §21.2's question. The pothole covers about 5% of the frame:

    * the frame mean is 0.924 — *above* the 0.90 threshold, so a frame-mean
      implementation rejects a genuine repair;
    * the lowest region is 0.418 — far below it, and far below the 1.000 an
      unchanged road scores.

    This test is the reason a reader can trust the module docstring, and it is
    the test that fails if anybody "simplifies" ``region_scores`` back to a
    single frame-wide mean.
    """
    measured = compare(street_photograph(), street_photograph(repaired=True))
    unchanged = compare(street_photograph(), street_photograph())

    assert measured.frame_mean is not None
    assert measured.region_min is not None
    assert measured.frame_mean == pytest.approx(0.924, abs=0.02)
    assert measured.region_min == pytest.approx(0.418, abs=0.03)

    # The two conclusions, stated as the comparisons the policy makes.
    assert measured.frame_mean > THRESHOLD, "a frame mean would reject this repair"
    assert measured.region_min <= THRESHOLD, "the region minimum accepts it"
    assert unchanged.region_min is not None
    assert unchanged.region_min > THRESHOLD, "and still rejects an unchanged road"


def test_the_minimum_region_window_floor_is_measured_not_guessed() -> None:
    """The sweep ``MIN_REGION_WINDOWS``' comment records, run.

    Three facts, and the middle one is the one nobody would guess:

    * from 1 to 32 the verdict is stable — twelve regions score (the four sky
      regions are flat in both frames) and the repair comes out at 0.418, so 16
      sits inside a band rather than on its edge;
    * at 48 a single region scores, which makes ``frame_mean`` equal to
      ``region_min`` and costs an operator the context those two numbers exist
      to give;
    * at 64 — every window in a region must be non-flat — nothing scores at all
      and a genuine repair is reported as a comparison that could not be made,
      which ``closure.verification.judge`` turns into a refusal.

    A floor that refuses real repairs is worse than no floor at all, which is
    why this is a test and not a comment.
    """
    before, after = street_photograph(), street_photograph(repaired=True)

    stable = {}
    for floor in (1, 4, 8, 16, 24, 32):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(imaging, "MIN_REGION_WINDOWS", floor)
            scores, _ = region_scores(before, after)
            stable[floor] = (len(scores), min(scores))

    assert {count for count, _ in stable.values()} == {12}
    assert all(lowest == pytest.approx(0.418, abs=0.03) for _, lowest in stable.values())
    assert imaging.MIN_REGION_WINDOWS in stable, "the shipped floor is inside the stable band"

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(imaging, "MIN_REGION_WINDOWS", 48)
        narrowed = compare(before, after)
    assert narrowed.regions == 1
    assert narrowed.frame_mean == narrowed.region_min

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(imaging, "MIN_REGION_WINDOWS", (CANVAS // GRID // WINDOW) ** 2)
        refused = compare(before, after)
    assert refused.regions == 0
    assert refused.region_min is None
    assert refused.frame_mean is None


def test_a_resubmitted_photograph_is_caught_by_the_hash_and_not_by_the_ssim() -> None:
    """Why the two guards are not redundant, measured.

    A re-encode of the same photograph scores 0.985 — which the 0.90 threshold
    already refuses, so the closure would be rejected either way. The hash is
    what makes the refusal *name the right thing*: a distance of 0 says "this is
    the same picture", and the SSIM alone would have said "no structural
    change" and sent a crew back to a finished job.
    """
    before = street_photograph()
    measured = compare(before, recoded(before))

    assert measured.hamming_distance == 0
    assert measured.region_min is not None
    assert measured.region_min > THRESHOLD


def test_a_change_in_a_featureless_region_moves_the_hash_and_no_region_score() -> None:
    """The documented hole, asserted rather than left as prose.

    A dark object in the sky band moves the dHash by nine bits and changes no
    region's score at all — because a region that is flat in both frames never
    reaches ``MIN_REGION_WINDOWS`` and is left out. That is the honest limit of
    a windowed SSIM over street photography, and the reason §21.2 does not end
    at this comparison: the citizen looking at the actual street is the next
    step, not an afterthought.
    """
    measured = compare(street_photograph(), street_photograph(extra=HASH_ONLY_CHANGE))

    assert measured.hamming_distance is not None
    assert measured.hamming_distance >= 6
    assert measured.region_min == pytest.approx(1.0, abs=0.001)
    assert measured.regions < GRID * GRID, "the sky regions did not score, in either frame"


def test_the_perceptual_hash_separates_a_re_upload_from_a_small_repair_by_two_bits() -> None:
    """**The table in ``ClosurePolicy.min_perceptual_distance``, measured.**

    This is the test that exists because the default was wrong. The floor was
    first set to 6 by reasoning — below the near-duplicate ceiling, far enough
    above zero that a re-encode could not clear it — and the first integration
    run rejected a genuine repair as a resubmitted photograph. The measurement
    shows why, and why no value fixes it by being bigger:

    * the same file re-encoded between q30 and q95, or rescaled between 0.5x
      and 1.5x, moves the hash by **0** bits;
    * a 4-pixel crop moves it by **2**;
    * a filled pothole over about 5% of the frame moves it by **4**.

    The separating band is 2 to 4 — one bit wide — because a 64-bit dHash is
    read off a 9x8 greyscale and a pothole at that scale spans two cells. So the
    guard is a near-duplicate veto, the SSIM comparison is what shows the scene
    changed (0.418 against 1.000 on the same pair), and this test's job is to
    fail if the floor is ever raised back into the band.
    """
    from PIL import Image

    before = street_photograph()

    for quality in (30, 50, 70, 95):
        assert compare(before, recoded(before, quality=quality)).hamming_distance == 0

    with Image.open(io.BytesIO(before)) as image:
        for scale in (0.5, 0.75, 1.5):
            buffer = io.BytesIO()
            resized = image.resize((int(image.width * scale), int(image.height * scale)))
            resized.save(buffer, format="JPEG", quality=85)
            assert compare(before, buffer.getvalue()).hamming_distance == 0

        buffer = io.BytesIO()
        image.crop((4, 4, image.width - 4, image.height - 4)).save(
            buffer, format="JPEG", quality=85
        )
        cropped = compare(before, buffer.getvalue()).hamming_distance

    repaired = compare(before, street_photograph(repaired=True)).hamming_distance

    assert cropped == 2
    assert repaired == 4
    assert cropped < ClosurePolicy().min_perceptual_distance <= repaired, (
        "the shipped floor must sit inside the measured band: above every "
        "re-upload distance and at or below a genuine repair's"
    )


#: How the citizen's phone was held, then the crew's, as EXIF writes it: upright,
#: the two portrait holds, and upside down.
HOLDS = [(6, 1), (1, 6), (6, 8), (3, 1)]


def _compare_as_served(
    root: Path, before: bytes, after: bytes, *, held: tuple[int, int]
) -> Comparison:
    """The comparison as production makes it: taken on two phones, then redacted.

    Through the real redaction, because that is where the tag is lost. §21.2
    reads the redacted copies and nothing else, so by the time ``compare`` runs
    there is no longer anything to say which way up either picture goes.
    """
    store = RedactedStore(root)

    def served(upright: bytes, orientation: int) -> bytes:
        taken = as_taken(upright, orientation=orientation)
        result = redact_image(taken, store=store, detector=FixedDetector([]))
        return store.resolve(result.uri).read_bytes()

    return compare(served(before, held[0]), served(after, held[1]))


def test_a_repair_photographed_in_portrait_is_not_called_a_resubmission(tmp_path: Path) -> None:
    """Both phones held the ordinary way, and the closure used to be refused.

    Not by the SSIM, which scores the pair about 0.42 whichever way up it lies.
    By the hash: a dHash reads gradients from left to right, so a picture on its
    side is read along its other axis, and there the same repair moves one bit
    instead of four. That is under the floor of three, so a finished job was
    reported as the "before" photograph sent in twice.
    """
    measured = _compare_as_served(
        tmp_path, street_photograph(), street_photograph(repaired=True), held=(6, 6)
    )

    assert measured.hamming_distance == 4
    assert measured.region_min == pytest.approx(0.418, abs=0.03)
    assert judge(measured, policy=ClosurePolicy()).passed


@pytest.mark.parametrize("held", HOLDS)
def test_an_unrepaired_road_is_refused_however_the_phones_were_held(
    tmp_path: Path, held: tuple[int, int]
) -> None:
    """**The direction that matters, and it is the opposite of the obvious one.**

    Two pictures at different angles never block a repair. They share no
    structure, the lowest region scores about 0.17, and the check reads that as
    change: it passed every such pair, including this one, where nobody has
    touched the road. Turning a phone was enough to close a job.
    """
    measured = _compare_as_served(
        tmp_path, street_photograph(), street_photograph(extra=HASH_ONLY_CHANGE), held=held
    )

    assert judge(measured, policy=ClosurePolicy()).failure_reason == "no_structural_change"


@pytest.mark.parametrize("held", HOLDS)
def test_a_resubmission_is_caught_however_the_phones_were_held(
    tmp_path: Path, held: tuple[int, int]
) -> None:
    """§15's guard, which a tag used to walk straight through at 31 bits apart."""
    before = street_photograph()
    measured = _compare_as_served(tmp_path, before, recoded(before), held=held)

    assert measured.hamming_distance == 0
    assert judge(measured, policy=ClosurePolicy()).failure_reason == "photograph_resubmitted"


def test_the_comparison_reads_the_tag_on_a_photograph_that_still_has_one() -> None:
    """``compare`` takes bytes, so it is right about any photograph it is given.

    Both halves of it. The hash honours the tag, and an SSIM that did not would
    be measuring a different picture from the one beside it.
    """
    before = street_photograph()
    measured = compare(as_taken(before), before)

    assert measured.region_min == pytest.approx(1.0, abs=0.01)
    assert measured.hamming_distance == 0


#: Every way an editor can turn a picture without redrawing it.
TURNS = ["ROTATE_90", "ROTATE_180", "ROTATE_270"]
MIRRORS = ["FLIP_LEFT_RIGHT", "FLIP_TOP_BOTTOM", "TRANSPOSE", "TRANSVERSE"]


@pytest.mark.parametrize("way", TURNS + MIRRORS)
def test_the_before_photograph_turned_in_an_editor_is_a_resubmission(
    tmp_path: Path, way: str
) -> None:
    """**A free pass on any job, for anybody with a rotate button.**

    A turned copy shares no structure with the original the way up it arrives, so
    the lowest region scores under 0.3 and reads as a repair, and the hashes are
    27 to 33 bits apart. Both guards have to turn it back first.
    """
    before = street_photograph()
    after = turned(before, way)
    as_it_lies, _ = region_scores(before, after)
    measured = _compare_as_served(tmp_path, before, after, held=(1, 1))

    assert min(as_it_lies) < 0.3
    assert measured.hamming_distance == 0
    assert measured.region_min is not None
    assert measured.region_min > THRESHOLD
    assert judge(measured, policy=ClosurePolicy()).failure_reason == "photograph_resubmitted"


@pytest.mark.parametrize("way", TURNS + MIRRORS)
def test_turning_a_photograph_of_an_unrepaired_road_does_not_pass_it(way: str) -> None:
    """The case the hash cannot catch, which is why the SSIM is turned too.

    Nine bits apart, so it is honestly not the same photograph, and the same is
    true of a copy compressed hard enough to move the hash past the floor. Lying
    straight, both are refused for showing no change. Turned, both used to pass.
    """
    measured = compare(street_photograph(), turned(street_photograph(extra=HASH_ONLY_CHANGE), way))

    assert measured.hamming_distance == 9
    assert judge(measured, policy=ClosurePolicy()).failure_reason == "no_structural_change"


@pytest.mark.parametrize("way", TURNS + MIRRORS)
def test_a_repair_is_still_a_repair_whichever_photograph_is_turned(way: str) -> None:
    """The guard has to look past the turn without looking past the repair.

    On its side this repair moves the hash one bit, under the floor of three. So
    turning only the "after" photograph to meet the "before" is not enough: when
    the "before" is the one on its side, as every portrait redacted before
    ``trust.orientation`` existed still is, they would meet lying down and a
    finished job would be called a resubmission.
    """
    before, after = street_photograph(), street_photograph(repaired=True)

    for pair in ((before, turned(after, way)), (turned(before, way), after)):
        measured = compare(*pair)
        assert measured.hamming_distance == 4
        assert measured.region_min == pytest.approx(0.418, abs=0.03)
        assert judge(measured, policy=ClosurePolicy()).passed


def test_two_featureless_frames_are_a_comparison_that_cannot_be_made() -> None:
    """A lens cap is not a failed verification.

    ``region_min`` is ``None`` rather than 1.0, and the distinction is the whole
    of ``closure.errors``' argument: recording this as a failure would return a
    possibly-finished job to a crew on the strength of a photograph nobody
    could read.
    """
    measured = compare(flat_photograph(), flat_photograph(grey=130))

    assert measured.regions == 0
    assert measured.region_min is None
    assert measured.frame_mean is None


def test_an_undecodable_photograph_refuses_instead_of_scoring_zero() -> None:
    """A decode failure raises; it does not become a maximally-different pair.

    Zero would be the worst possible answer: it is below every threshold, so a
    corrupt upload would *pass* a closure. ``imaging`` refuses, and
    ``trust.phash`` swallowing the same failure is the deliberate asymmetry its
    docstring explains.
    """
    with pytest.raises(VerificationFailedError) as refusal:
        compare(street_photograph(), unreadable_photograph())

    assert "would not decode" in str(refusal.value)


def test_the_measurement_does_not_depend_on_the_order_of_the_arguments() -> None:
    """Symmetric, so a form that posts the pair backwards is not a different number.

    It still does not pass: a reversed pair is caught by the fact that §21.2
    only accepts a verification once, from ``pending_verification``, and by the
    citizen. But a comparison whose value depended on argument order would make
    a verdict unreproducible from the recorded addresses, and the event carries
    both.
    """
    before, after = street_photograph(), street_photograph(repaired=True)
    for second in (after, turned(after, "ROTATE_90")):
        forwards = compare(before, second)
        backwards = compare(second, before)

        # Not exactly: turned, the same windows are added up in another order.
        assert forwards.region_min == pytest.approx(backwards.region_min)
        assert forwards.frame_mean == pytest.approx(backwards.frame_mean)
        assert forwards.hamming_distance == backwards.hamming_distance


def test_a_comparison_carries_no_verdict() -> None:
    """``Comparison`` has no ``passed`` field, and that is a design assertion.

    The policy's threshold is read in exactly one place
    (``closure.verification.judge``) and the SSIM comparison is inverted in
    exactly one place, which is the same place. A ``passed`` attribute here
    would mean a second module knew which direction the comparison runs — the
    failure mode ``imaging``'s module docstring names.
    """
    measured = compare(street_photograph(), street_photograph(repaired=True))

    assert not hasattr(measured, "passed")
    assert not hasattr(measured, "threshold")
    assert set(type(measured).__dataclass_fields__) == {
        "region_min",
        "frame_mean",
        "regions",
        "windows",
        "hamming_distance",
    }


def test_the_floor_is_below_the_windows_a_region_holds() -> None:
    """A constant-consistency check, so the grid cannot be re-tuned into nonsense.

    If ``GRID`` or ``WINDOW`` changed such that a region held fewer windows than
    the floor requires, *every* region would be excluded and every comparison
    would refuse — a total outage of the closure loop whose only symptom is
    ``VerificationFailedError`` on every job. The arithmetic is cheap and the
    failure is not.
    """
    windows_per_region = (CANVAS // GRID // WINDOW) ** 2

    assert CANVAS % GRID == 0
    assert (CANVAS // GRID) % WINDOW == 0
    assert 0 < imaging.MIN_REGION_WINDOWS < windows_per_region
