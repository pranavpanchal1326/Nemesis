"""§21's closure loop — the fix for the trust-collapse mechanism (§3.1).

**Read in this order.** This file is a reading order, not an API surface: the
modules import each other, and a reader who starts in the middle will see the
verification refused in three places and conclude it is refused nowhere.

``errors``
    What can go wrong, as types the API maps once. Read the docstring before
    anything else here: it explains why a *failing* verification is not an
    error and a *failed* verification is, which is the distinction the rest of
    the package is built around.
``imaging``
    §21.2's structural comparison, in first-party code over Pillow because
    scikit-image lives in the ``ml`` extra and the gate's one check would
    otherwise be untestable in the image the suite runs in. The decisive number
    is the **lowest-scoring region of a 4x4 grid**, not the frame mean, and the
    measurement that forced that is in the module docstring. Nothing in this
    module knows which direction the comparison runs.
``verification``
    The Phase 15 gate, executed. ``verify`` computes the verdict — there is no
    parameter that could assert one — and ``require_verified`` is what refuses a
    closure that has none. It also owns ``record_complaint_closure``, because a
    cluster's forty reports each need the fact on their own chain.
``confirmation``
    §21.2's citizen loop: the question, the answer, the window, and what
    silence means. The module the product exists for. Also §6.5's reopening
    path, and the one place an auto-confirmed closure is kept distinguishable
    from a confirmed one — four separate mechanisms, listed there.
``notifications``
    §21.1's fallback chain, on a worker that cannot block a closure. Push and
    SMS are honestly ``unavailable`` rather than silently failing, and the chain
    ends at a row that was always there.
``streaks``
    §21.3's retention mechanic, shipped as the visible streak and deliberately
    **not** as the priority boost. The docstring is the argument: a queue lever
    driven by a resettable, self-asserted device fingerprint would be the fraud
    §11.3 exists to catch, built in by the accountability feature.

**The sequence, end to end.** A crew finishes and the department submits the job
(``workflow.transitions``, ``submit_for_verification``) → the before/after pair
is compared and the verdict recorded (``verification.verify``); a failure returns
the job to the crew and resolves nothing → the reports become ``resolved`` and
every reporter is asked (``confirmation.request``, ``notifications.enqueue``) →
a confirmation closes the loop, a dispute reopens and escalates, and silence
auto-confirms as **unconfirmed** (``confirmation.respond``,
``confirmation.sweep``).

**What this package deliberately does not do.**

* It does not compute a contractor's rating from these closures. §16.1 forbids a
  collapsed star rating and §44 requires an auto-confirmed closure to be
  distinguishable *in the rating*; both are Phase 17's, which also owns the
  §6.5 appeal path that a firm answers an unfair dispute through. What this
  phase guarantees is that the data Phase 17 reads has never conflated the two.
* It does not detect that a repair failed again weeks later. A recurrence is a
  new report, which the dedup stage will cluster against the same incident —
  Phase 17's equity and anomaly surfaces are where "this keeps coming back"
  becomes a finding.
* It does not deliver a push notification or an SMS. Neither transport exists in
  this deployment; ``notifications`` records that as ``unavailable`` rather than
  as a failure, and the chain's guaranteed last hop is the in-app row.
* It does not render anything. The citizen's confirmation screen and the
  officer's verification panel are Track E's, and none of the five closure
  events is bound to a surface yet — the same carry Phase 14 recorded.
"""

from __future__ import annotations
