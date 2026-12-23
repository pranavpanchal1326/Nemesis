"""§21.2's structural comparison — SSIM in first-party code, over Pillow.

**Why this is not ``skimage.metrics.structural_similarity``.** The blueprint's
§44 register names scikit-image, and scikit-image lives in the ``ml`` extra,
which is installed only into the ``worker-ml`` image. The API image the test
suite runs in does not have it. So importing it here would put the *one check
the Phase 15 gate turns on* — "a closure cannot reach ``resolved`` without a
passing SSIM delta" — behind a dependency the suite cannot exercise, which is
precisely the trade Phase 8 refused for ``imagehash`` and ``exifread``:

    "they would have lived in the ml image, and the two §11.1 checks that depend
    on them would have been untestable in the image the suite runs in."

The same reasoning lands in the same place, and the honesty cost is stated
rather than glossed: **this is not scikit-image's number.** See
``structural_similarity`` below on exactly how it differs, and ADR-0076 on why
the threshold is recorded with every verdict rather than assumed from a
document.

**What the measure actually answers.** SSIM is bounded in [-1, 1] and 1.0 means
structurally identical. §21.2 wants *change*, so the closure policy's
``ssim_threshold`` is an **upper** bound: the comparison passes when similarity
is at or below it. Every function here returns a similarity and nothing here
inverts it — the inversion happens once, in ``closure.verification``, where the
policy is also read. Two places that each half-invert a comparison is how a
closure loop starts accepting photographs of unrepaired roads.

**The decisive number is regional, not frame-wide, and that is the single most
important thing in this module.** The obvious implementation — mean SSIM over
the whole frame — does not work for this problem, and it does not fail subtly.
Measured on the synthetic pair ``tests/closure_fixtures.py`` builds, whose only
difference is a filled pothole covering about 5% of the frame: frame mean 0.924
repaired against 1.000 unrepaired. With a threshold anywhere below 0.92 the
repair is rejected; anywhere above it, so is nothing. A patched pothole is a
*small local* change and averaging it across a frame of unchanged tarmac and sky
dilutes it to noise.

So ``region_scores`` divides the canvas into a 4x4 grid and
``closure.verification`` judges the **lowest-scoring region**: the question
§21.2 actually asks is "did some part of this scene change materially", not
"is the photograph different on average". On the same synthetic pair the
lowest region scores 0.418 repaired against 1.000 unrepaired, which a 0.90
threshold separates with room on both sides.
``test_closure_imaging.py`` holds both numbers, so the frame-mean implementation
cannot be restored without the comparison it fails reappearing as a test.

**What that costs, stated plainly.** A minimum is sensitive to *any* local
difference, so a crew that photographs the same unrepaired road from two steps
to the left produces a region that changed and can pass. That is a real hole
and it is not closed here — it is why the loop has three more parts: the
perceptual-hash floor (same photograph, refused), the citizen who is looking at
the actual street, and the §6.5 dispute path. A verification is evidence, not a
verdict, and ADR-0076 says so where the threshold is argued.

**The perceptual hash is reused, not reimplemented.** ``trust.phash`` already
computes a 64-bit dHash and already explains why dHash and not aHash or pHash.
§15's resubmission guard is the *same* measurement read for the opposite
decision — "these are the same photograph" instead of "this is a re-upload" —
so it uses the same hash. The two thresholds are separate policy fields because
they are separate decisions; the hash is one implementation.

**Both measures look past a turn.** Turn the "before" photograph in any editor
and it shares no structure with itself: the lowest region scores 0.167 to 0.246
over the three turns and four mirrored copies, which reads as a repair, and the
hashes were 27 to 33 bits apart. So the untouched photograph closed any job.
``trust.phash.nearest_turn`` now finds which of the eight ways of laying the pair
down brings them closest, and gives the distance there: 0 for every one of those
copies.

The SSIM is taken there as well as the way up they arrived, and the more alike
of the two stands. The hash alone is not enough, because heavy compression can
move it past the floor. An unturned copy is then still refused, for showing no
change; a turned one had nothing behind the hash and passed. Taking the more
alike means looking for a turn can only ever make a closure harder to pass.
ADR-0076 has the measurements, including that genuine repairs still do.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from nemesis.observability.logging import get_logger
from nemesis.trust.orientation import upright
from nemesis.trust.phash import HASH_BITS, nearest_turn

if TYPE_CHECKING:
    from PIL.Image import Image as Picture

log = get_logger(__name__)

#: The square both images are resampled onto before comparison.
#:
#: **A fixed canvas is required, and it is also a decision with a consequence.**
#: SSIM is defined for two images of identical dimensions, and a "before"
#: photographed by a citizen on a phone and an "after" photographed by a crew on
#: a different phone agree on nothing — not the resolution, not the aspect
#: ratio, not which way up the file is. ``trust.orientation`` settles the last
#: and this settles the other two.
#:
#: What that costs: resampling to a square *discards aspect ratio*, so a
#: portrait and a landscape photograph of the same repaired road are stretched
#: differently and score as less similar than they are. That direction is the
#: safe one — it makes the comparison *more* likely to report change, i.e. more
#: likely to pass a closure — which is why it is not the only check. The
#: perceptual-hash floor is what stops "more likely to pass" from becoming
#: "passes on a resubmission", and the §21.2 loop ends at a citizen who is
#: looking at the actual street.
#:
#: 256 rather than 512: the window count is quadratic in this number, the
#: comparison runs inline in a request, and the structure SSIM reads survives a
#: 256-pixel downscale. Rather than 128, because an 8x8 window on a 128-pixel
#: canvas covers 1/256th of the frame and a pothole is smaller than that.
CANVAS: Final = 256

#: Side of the non-overlapping comparison window, in pixels on the canvas.
WINDOW: Final = 8

#: The comparison grid: ``GRID`` x ``GRID`` regions, each ``CANVAS / GRID``
#: pixels square and holding ``(CANVAS / GRID / WINDOW) ** 2`` windows.
#:
#: 4 rather than 8 or 2, and the trade is in both directions. Larger regions
#: dilute a small repair back towards the frame mean this grid exists to escape;
#: smaller ones make the *minimum* over many regions increasingly likely to find
#: an honest difference — camera shake, a parked car, a shadow — and read it as
#: a repair. At 4 a region is 1/16th of the frame, which is roughly the scale of
#: the thing a municipal work order is about: a pothole, a broken pavement slab,
#: a collapsed drain cover. A repair materially smaller than that is not
#: verifiable from a street-level photograph by any threshold, and the honest
#: answer there is the citizen's confirmation rather than a finer grid.
GRID: Final = 4

#: Windows a region needs before its score is trusted — a quarter of the 64 it
#: holds.
#:
#: **A floor is needed and a high one is actively wrong, which is not obvious.**
#: The need: a region that is almost entirely flat contributes two or three
#: non-flat windows, and a mean over three windows is noise that the *minimum*
#: over regions would then select for. The trap is at the other end, and it was
#: measured rather than reasoned about. Sweeping the floor over the synthetic
#: repaired pair in the module docstring: from 1 to 32 the verdict is stable —
#: twelve of the sixteen regions score (the four sky regions are flat in both
#: frames) and the repair comes out at 0.418. At 48 exactly one region scores,
#: so the "minimum over regions" is one region's mean and ``frame_mean``
#: collapses onto ``region_min``, which costs an operator the context those two
#: numbers exist to give (see ``Comparison``). At 64 — every window in a region
#: must be non-flat — *nothing* scores, and a genuine repair is reported as a
#: comparison that could not be made, which ``closure.verification`` turns into
#: a refusal. A floor that refuses real repairs is worse than no floor at all.
#:
#: 16 is taken from the stable band rather than from its edge, because the band's
#: width is the evidence and a value at its boundary would make the next change
#: to ``WINDOW`` or ``GRID`` a silent re-fit. ``test_closure_imaging.py`` holds
#: the whole sweep, so none of this can be changed back without the failure
#: reappearing as a test.
MIN_REGION_WINDOWS: Final = (CANVAS // GRID // WINDOW) ** 2 // 4

#: SSIM's stabilising constants, at the standard K1=0.01 / K2=0.03 for 8-bit
#: data. Named rather than inlined because the formula below is unreadable
#: enough without two magic numbers in it, and because a reader checking this
#: against the paper should be able to find them.
_L: Final = 255.0
_C1: Final = (0.01 * _L) ** 2
_C2: Final = (0.03 * _L) ** 2

#: Windows whose *combined* variance is below this are treated as flat and left
#: out of the mean.
#:
#: **Without this the measure is dominated by sky and asphalt.** A street
#: photograph is mostly featureless regions, and SSIM on two flat windows is
#: ~1.0 whatever is in the interesting third of the frame — so a genuinely
#: repaired road scores 0.96 because 700 of its 1024 windows were empty in both
#: pictures and agreed about it. Dropping them makes the score describe the part
#: of the frame that changed. The threshold is low (a variance of 25 is a
#: standard deviation of 5 grey levels, i.e. visible texture) so that only
#: genuinely uniform regions are excluded.
#:
#: The failure mode is handled rather than ignored: a pair where *every* window
#: is flat yields no windows at all, and ``structural_similarity`` returns
#: ``None`` for it instead of dividing by zero. Two photographs of a blank wall
#: are a comparison this function cannot make, which is a refusal
#: (``VerificationFailedError``) and not a pass.
FLAT_VARIANCE_FLOOR: Final = 25.0


@dataclass(frozen=True, slots=True)
class Comparison:
    """What the two photographs measured, with no verdict in it.

    **No ``passed`` field, deliberately.** The verdict needs the tenant's
    closure policy, and a dataclass that carried one would mean the thresholds
    were read somewhere in this module — at which point there are two places
    that know which direction the SSIM comparison runs.
    ``closure.verification`` owns the verdict and records the thresholds it
    used alongside it.

    **``region_min`` is the decisive number and ``frame_mean`` is context.**
    Both are reported because an operator looking at a surprising verdict needs
    to know which it was: a region minimum of 0.6 with a frame mean of 0.98 is
    one patch of road repaired, and 0.6 with a frame mean of 0.62 is a
    photograph of somewhere else.
    """

    #: Lowest-scoring region's mean SSIM, in [-1, 1], the way up the pair is most
    #: alike. The number the closure
    #: policy's threshold is compared against. ``None`` when the pair had no
    #: region with enough non-flat windows to score — see ``region_scores``.
    region_min: float | None
    #: Mean SSIM over every non-flat window in the frame, for context. ``None``
    #: under the same condition.
    frame_mean: float | None
    #: Regions that scored, out of ``GRID ** 2``.
    regions: int
    #: Non-flat windows that contributed, for an operator asking why a score
    #: looks odd.
    windows: int
    #: dHash Hamming distance, 0-64, at whichever of the eight ways of turning or
    #: mirroring the pair brings them closest. ``None`` when either image's hash
    #: could not be computed, which ``trust.phash`` returns rather than raising.
    hamming_distance: int | None


def region_scores(before: bytes, after: bytes) -> tuple[tuple[float, ...], int]:
    """Mean SSIM per region, and the total non-flat window count.

    Regions with fewer than ``MIN_REGION_WINDOWS`` comparable windows are left
    out entirely rather than scored on what they have: the caller takes a
    *minimum*, so a noisy three-window mean would be selected for precisely
    because it is noisy.

    **How this differs from scikit-image, stated so a number from one is never
    compared with a number from the other.**

    * *Windows are non-overlapping 8x8 tiles*, where scikit-image slides a 7x7
      window one pixel at a time. On a 256x256 canvas that is 1024 windows
      instead of 62,500 — the difference between a few milliseconds of pure
      Python in a request handler and several seconds of it. The mean over a
      tiling estimates the same quantity with more variance, so a *single*
      comparison here can sit a few hundredths away from scikit-image's answer.
    * *The window is uniform, not Gaussian.* scikit-image's default weights the
      window centre; this does not. Uniform weighting is the original paper's
      8x8 formulation and is what makes a non-overlapping tiling meaningful at
      all.
    * *Flat windows are excluded.* scikit-image includes them. See
      ``FLAT_VARIANCE_FLOOR`` for why, and note that this is the change with the
      largest effect on the number — on street photography it typically moves
      the score down, because it stops sky and tarmac voting.
    * *The result is per region, and the decision is a minimum.* scikit-image
      returns one number for the frame. See the module docstring: the frame
      number does not answer §21.2's question.
    * *Both images are resampled to a fixed square.* scikit-image requires
      callers to have done that already. See ``CANVAS``.

    The consequence is accepted and defended in one place: the threshold is a
    tenant policy field whose default was chosen against *this* implementation,
    and every verdict records the threshold it was judged against. A deployment
    that later swaps in scikit-image has to re-fit the default, and the recorded
    thresholds are what make the old verdicts still readable.

    Returns ``((), 0)`` when nothing was comparable. Raises
    ``VerificationFailedError`` only if an image will not decode — the caller
    distinguishes "cannot compare" from "compared and found no change".
    """
    return _score(_greyscale_canvas(before).tobytes(), _greyscale_canvas(after).tobytes())


def _score(left: bytes, right: bytes) -> tuple[tuple[float, ...], int]:
    """``region_scores``, over two canvases already made."""
    block = CANVAS // GRID

    totals = [0.0] * (GRID * GRID)
    counts = [0] * (GRID * GRID)
    for top in range(0, CANVAS, WINDOW):
        for left_edge in range(0, CANVAS, WINDOW):
            score = _window_ssim(_window(left, top, left_edge), _window(right, top, left_edge))
            if score is None:
                continue
            cell = (top // block) * GRID + (left_edge // block)
            totals[cell] += score
            counts[cell] += 1

    scores = tuple(
        totals[cell] / counts[cell]
        for cell in range(GRID * GRID)
        if counts[cell] >= MIN_REGION_WINDOWS
    )
    return scores, sum(counts)


def compare(before: bytes, after: bytes) -> Comparison:
    """Everything §21.2 measures about a before/after pair.

    One function rather than three calls at the call site, because the
    measurements are read together and the only safe way to read them together
    is to have them produced together: a caller that computed the SSIM, decided,
    and then computed the hash has a code path where the resubmission guard is
    skipped.
    """
    left, right = _greyscale_canvas(before), _greyscale_canvas(after)
    scores, windows = _score(left.tobytes(), right.tobytes())
    nearest = nearest_turn(before, after)
    if nearest is not None and nearest.turn is not None:
        met = _score(left.tobytes(), _turned(right, nearest.turn).tobytes())
        # ``max`` keeps the way up they arrived when the two agree, and a way up
        # with nothing to score loses to one that has something.
        scores, windows = max(
            (scores, windows), met, key=lambda scored: min(scored[0], default=-math.inf)
        )
    if nearest is None:
        log.info(
            "closure_perceptual_distance_unavailable",
            note=(
                "one of the two artefacts produced no dHash, so §15's resubmission "
                "guard cannot be applied to this pair; closure.verification refuses "
                "the verification rather than passing it without the guard"
            ),
        )
    return Comparison(
        region_min=min(scores) if scores else None,
        frame_mean=sum(scores) / len(scores) if scores else None,
        regions=len(scores),
        windows=windows,
        hamming_distance=None if nearest is None else nearest.distance,
    )


def _turned(canvas: Picture, turn: str) -> Picture:
    """The canvas turned. It is square, so this is the canvas of the turned picture."""
    from PIL import Image  # a decode dependency, not an import-time one

    return canvas.transpose(Image.Transpose[turn])


def _greyscale_canvas(source: bytes) -> Picture:
    """``CANVAS`` x ``CANVAS``, one byte per pixel.

    Greyscale *before* the resize, for the reason ``trust.phash`` gives: the
    other order resamples three channels and throws two away.

    A decode failure propagates as ``VerificationFailedError`` rather than being
    swallowed the way the perceptual hash swallows it. The two are different
    decisions about the same failure: losing the duplicate check for one
    submission costs a fraud signal, while losing the SSIM comparison for a
    closure would mean admitting the closure with nothing checked — so one
    degrades and the other refuses.
    """
    from PIL import Image  # a decode dependency, not an import-time one

    from nemesis.closure.errors import VerificationFailedError

    try:
        with Image.open(io.BytesIO(source)) as image:
            # A no-op on the redacted copies §21.2 compares, which are upright
            # with no tag. It is here because ``nearest_turn`` honours one,
            # and both halves of ``compare`` have to be of the same picture.
            grey = upright(image.convert("L"))
            return grey.resize((CANVAS, CANVAS), _resample_filter(Image))
    except Exception as exc:
        raise VerificationFailedError(
            f"a closure photograph would not decode ({type(exc).__name__}). The "
            f"comparison cannot be performed, so the verification is refused rather "
            f"than recorded as a pass — a closure admitted without a comparison is the "
            f"honour system §21.2 exists to replace. Re-upload the evidence."
        ) from exc


def _window(pixels: bytes, top: int, left: int) -> tuple[int, ...]:
    return tuple(
        pixels[(top + row) * CANVAS + left + column]
        for row in range(WINDOW)
        for column in range(WINDOW)
    )


def _window_ssim(x_values: tuple[int, ...], y_values: tuple[int, ...]) -> float | None:
    """SSIM for one window pair, or ``None`` if both windows are flat.

    The population (biased) variance, not the sample variance: the window is the
    whole of the thing being described, not a sample from it, and the N-1
    correction would make a 64-pixel window's variance 1.6% larger for no reason
    anybody could state.
    """
    count = len(x_values)
    mean_x = sum(x_values) / count
    mean_y = sum(y_values) / count
    var_x = sum((value - mean_x) ** 2 for value in x_values) / count
    var_y = sum((value - mean_y) ** 2 for value in y_values) / count
    if var_x < FLAT_VARIANCE_FLOOR and var_y < FLAT_VARIANCE_FLOOR:
        return None
    covariance = (
        sum((x - mean_x) * (y - mean_y) for x, y in zip(x_values, y_values, strict=True)) / count
    )
    numerator = (2 * mean_x * mean_y + _C1) * (2 * covariance + _C2)
    denominator = (mean_x**2 + mean_y**2 + _C1) * (var_x + var_y + _C2)
    return numerator / denominator


def _resample_filter(image_module: Any) -> Any:
    """``LANCZOS``, through the enum Pillow actually exposes.

    The same two lines ``trust.phash`` carries, and not shared with it on
    purpose: importing a private helper across packages to save four lines is
    how ``trust`` acquires a reason to care about ``closure``. Pillow 10 moved
    these constants onto ``Image.Resampling`` and 12 is expected to drop the
    aliases; this codebase runs its tests under ``filterwarnings = ["error"]``,
    so the deprecation would surface as a failing closure verification.
    """
    resampling = getattr(image_module, "Resampling", None)
    return resampling.LANCZOS if resampling is not None else image_module.LANCZOS


__all__ = [
    "CANVAS",
    "FLAT_VARIANCE_FLOOR",
    "GRID",
    "HASH_BITS",
    "MIN_REGION_WINDOWS",
    "WINDOW",
    "Comparison",
    "compare",
    "region_scores",
]
