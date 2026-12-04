# One contractor is getting most of the work

- **Severity:** info — nothing is broken, nothing is degraded, and **nothing here
  is an accusation**. This page is how an operator answers "is this a thin market
  or a pattern?" with evidence, and how they avoid answering it with a guess.
- **Owner:** BIZ
- **Alerts:** `nemesis_contractor_selection_rank` shifting away from 1, and the
  `concentration_warning` flag on `GET /api/v1/work-orders/assignment-distribution`.

> **Read this before doing anything.** A high concentration is not misconduct. In
> a district with two certified firms for storm drains, 100% to one of them for a
> month is arithmetic. §6.5 is binding here: this system makes measurements with
> their inputs attached, and the contractor's own view of their record and the
> appeal path ship in **Phase 17**, which has not landed. So nothing on this page
> ends in a finding against a firm, and no contractor is excluded, suspended or
> spoken to on the strength of a report alone.
>
> The reflex to avoid is reaching for the exclusion list. Excluding a firm is a
> policy revision with an approver's name on it, it is visible to that firm's
> future, and doing it to make a graph look better is the thing a fair
> procurement process exists to prevent.

## Symptoms

- `concentration_warning` true on the distribution report, with the
  Herfindahl-Hirschman index above the assignment policy's threshold.
- `nemesis_contractor_selection_rank` developing a tail: a histogram piled at 1
  means the ranking is being followed, and mass at 3+ means somebody is reaching
  past the top of the list.
- A journalist, councillor or losing bidder asks who has been getting the work.
  This page is also the procedure for answering that honestly.

Not this page:

- **A department head objecting that the report shows other departments.** It is
  tenant-wide by design and the response says `scope: "tenant"`; ADR-0075 holds
  the argument.
- **A contractor disputing a rate-card deviation.** Different surface, different
  page — that is §17.2 and `nemesis_rate_card_deviations_total`.
- **An empty report.** `concentration_index` is `null`, not zero, when nothing
  has been assigned in the window. That is the honest answer to "no data", not a
  perfectly competitive market.

## How to confirm

Read the report itself first, over HTTP, as a department head or analyst:

```bash
curl -s -H "Authorization: Bearer <TOKEN>" "http://localhost:8000/api/v1/work-orders/assignment-distribution?window_days=90" | python -m json.tool
```

Three numbers decide whether this is a market or a pattern:

- `shares[].share` — volume per firm. High on its own means little.
- `concentration_index` — the HHI, the measure competition regulators use, which
  is why the threshold can be argued about in language that exists outside this
  product.
- `shares[].times_passed_over_top_candidate` and `passed_over_fraction` — **this
  is the signal.** A firm with 80% that was ranked first every time is a thin
  market. A firm with 30% that was ranked third every time is a pattern.

Then ask how many firms could legally have been chosen. A concentration with one
eligible bidder is not a finding:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT c.name, count(DISTINCT cc.taxonomy_node_id) AS certified_categories, c.computed_rating->>'score' AS rating FROM contractors c LEFT JOIN contractor_certifications cc ON cc.contractor_id = c.id AND cc.tenant_id = c.tenant_id AND (cc.valid_until IS NULL OR cc.valid_until > current_date) WHERE c.tenant_id = '<TENANT>' GROUP BY 1, 3 ORDER BY 2 DESC"
```

And who made the decisions, which the log records and the report aggregates away:

```bash
docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT e.actor_id, e.payload->>'assignee_id' AS firm, e.payload->>'selection_rank' AS rank, count(*) FROM events e WHERE e.tenant_id = '<TENANT>' AND e.event_type = 'work_order_assigned' AND e.payload->>'assignee_type' = 'contractor' AND e.occurred_at > now() - interval '90 days' GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 30"
```

A `selection_rank` of 1 throughout, concentrated on one firm, with one or two
certified bidders in the category, is a procurement problem and not a conduct
one. Ranks of 2 and above, concentrated on one firm and one actor, is the case
this surface was built to make visible.

## Immediate mitigation

**There is no outage to mitigate, and that is the point of this section.** What
follows is what may legitimately be done today:

1. **Record what the report said, with its window.** The numbers move as work is
   assigned, so a screenshot without `since` and `window_days` is not evidence.
   The response carries both.
2. **Check the certified field.** If the concentration is a supply problem, the
   action is contractor onboarding, which is a control-plane task and fixes the
   cause.
3. **Review the ranking policy, through the policy lifecycle.** If the weights
   are producing a ranking nobody agrees with — rating weighted so heavily that
   one firm wins everything — that is a draft → review → approve → activate on
   `assignment_policy`, backtestable, with an approver's name on it. Not an edit
   under pressure.
4. **If the honest conclusion is that a specific person has been passing over
   the ranking**, that is an HR and procurement matter outside this system. Hand
   over the actor query above and stop. Do not exclude the firm: the firm may
   have done nothing, and the exclusion lands on them rather than on whoever
   chose them.

What must not be done: assigning work to a different firm to move the index;
excluding a contractor to clear a warning; deleting or amending assignment events
(they are hash-chained, so the attempt is detectable and the chain breaks).

## Root cause investigation

Three causes, and they look identical on the report's first number:

1. **A thin certified market.** Few firms certified for the category, or
   certifications lapsed so the ranking has nobody left to offer. Confirm with
   the certification query; `valid_until` in the past is the common cause and it
   is an administrative one.
2. **A ranking policy that produces a single winner.** The §15.3 score is a
   weighted sum of certification, workload, rating and locality. Weights that sum
   to one but load almost all of it onto rating make the highest-rated firm win
   every time, deterministically, by design — and the rank will read 1
   throughout, which is the tell that distinguishes this from the third cause.
   Read the active document:

   ```bash
   docker compose exec -T postgres psql -U nemesis -d nemesis -tAc "SELECT revision, body FROM policy_versions WHERE tenant_id = '<TENANT>' AND kind = 'assignment_policy' AND status = 'active'"
   ```

3. **The ranking being overridden.** Ranks above 1, concentrated. The rank is
   computed by the server and recorded in the event — a client cannot send one,
   and `AssignRequest` refuses the field outright — so a rank of 3 in the log
   means the server offered a better candidate and somebody chose this one. That
   is the pattern; it is still not, by itself, misconduct. A department head may
   have a reason the ranking cannot see, which is why the next phase gives them
   somewhere to write it.

## Prevention

- **Already enforced.** The rank is the server's: `workflow.assignment` computes
  it, the API's request model forbids a client-supplied `selection_rank`, and
  `test_workflow_assignment.py` asserts `assign()` has no such parameter.
  Favouritism cannot be laundered through the payload.
- **Already enforced.** The report reads **every** assignment from the event log
  rather than the current `assigned_to_id`, so a job reassigned away from a firm
  stays in its history. `scripts/gate_phase14.py` clause 2 seeds the deliberate
  pattern — three jobs to the second-ranked firm — and fails if the report does
  not report it, with a negative control in the suite so the warning means
  something.
- **Phase 17** owns `anomaly_flagged`, the contractor's view of their own record,
  and the appeal path §6.5 requires to ship with any accusation. Until it lands,
  this page's refusal to conclude anything is the control, and it is a weak one:
  it depends on whoever reads the report. That is the honest state and it is in
  `docs/BACKLOG.md`.
- **Phase 23** adds the per-department cut, so a concentration can be localised
  without reading the raw log.
