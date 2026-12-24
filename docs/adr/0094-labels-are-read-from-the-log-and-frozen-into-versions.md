# 0094 — Labels are read from the log, and frozen into versions

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** AI · PROD
- **Blueprint:** §9.1, §11.4, §14.3, §21, §22.4, §44
- **Backlog:** B-11.1, B-11.2 · **Related:** ADR-0029, ADR-0043

## Context

Phase 11 starts from one idea: every human decision is training data. Reading
the code to build it showed that much less was usable than the plan assumed.

- **Nobody could say what category a report belongs to.** No route, screen or
  command recorded it, so the classifier had no source of labels at all.
- **"Approve" on a possible duplicate has no stated meaning.** The queue offers
  the same three words for a gas leak, a forged photograph and two reports that
  might be one. Nothing says whether approving means "the same incident".
- **Nothing calls `dedup.merge.revert`.** An undone merge is the clearest label
  the duplicate check could have, and no operator can produce one.
- **Citizen answers are usable today**, as judgements on the photograph check.

## Decision

**1. Labels are derived from the event log and stored nowhere else.** A label
table fed by hooks would be a second record that could miss a decision or
disagree with it. `labels.derive` is a pure function of events already recorded.

**2. There are three kinds**, one per model or check they can measure:

| Kind | Answered by | Judged against |
|---|---|---|
| `category` | `category_judged` | the last `classification_scored` before it |
| `incident` | `cluster_merge_reverted` | that report's `cluster_match_found` |
| `repair` | `citizen_confirmed`, `citizen_disputed` | the last `ssim_verification_completed` |

Reviews of fraud and safety flags label none of these and are not counted.

**3. An answer that does not fit the question is counted, never converted.**
Approve and reject on a possible duplicate are reported as `answer_not_defined`.
An unanswered confirmation is `nobody_answered`, because §44 does not let
silence stand for agreement.

**4. `category_judged` is new, and it does not move the report.** Severity,
deadline, department and any work order follow from the category the classifier
chose. Changing it underneath them would leave a case that disagrees with itself.
The route answers `report_changed: false`. Agreement is recorded as well as
correction, or every model would measure as wrong.

**5. A measurement names a version.** `nem labels build` copies the examples into
a numbered set with a SHA-256 over all of them, the event behind each, the
cut-off, the rules and the version it replaced. `verify` recomputes the hash and
checks each example against the log. `export` refuses a set that fails.

**6. The split depends on the incident's id alone.** Reports of one incident stay
on one side, using the first incident a report was put in, so undoing a merge
cannot move it. A held-out report can never become a fitting one.

**7. A set holds no free text and no media.** It outlives the retention clock on
the report, so evidence is an allow-list of scores and model names.

## Consequences

- Category labels need somebody to give them, and the console has no control for
  it yet. Until it does, they arrive only through the API.
- Labels lean towards the reports staff choose to look at. Choosing which ones
  to ask about is B-11.5, and no accuracy figure from these sets should be quoted
  as city-wide before it exists.
- `incident` can only say "different", and only once an operator can undo a
  merge. It measures wrong merges and cannot measure missed ones.
- Archiving a partition does not break a version. `verify` then reports those
  events as missing from the log, which is not a failure.
- A rebuild at an old cut-off gives the same labels unless a transaction open at
  that moment committed afterwards. The stored version is the authority.

## Alternatives rejected

**Store labels as decisions are made.** Rejected for the reason in decision 1.

**Reuse the Phase 7 evaluation sets.** They hold what a policy *should* decide
for chosen reports, and one is published at a time. These hold what people said
the truth was, keep every version, and record what the model had answered.

**Read "approve" as "same incident".** Likely what many reviewers mean, and a
label nobody gave.
