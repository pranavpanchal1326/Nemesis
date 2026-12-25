# 0088 — The agent gives reasons from a list, and never chooses a tool from a resident's words

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** DATA · SEC
- **Blueprint:** §12.4, §14.3, §22, §25.1
- **Changes:** B-16.4, which asked for a free-text justification and a confidence

## Context

Two sentences in the plan pull against each other. §12.4 wants the model's own
words and its confidence in the event. §25.1 lists text typed by a resident as a
way to manipulate the agent.

The log is append-only and what may be erased from it is undecided (gap G19). A
model asked to explain itself can quote a neighbour's report into it for good.
And a model's stated confidence is not a measurement.

## Decision

- **Reasons come from a fixed list.** Those that can be checked against the
  evidence are: a reason the evidence does not support is dropped. Two are the
  model's reading of the descriptions, and the screen says so.
- **"Same problem" needs a named incident and one supporting fact** (distance,
  time or photographs). Otherwise it becomes "cannot tell". Wrongly joining two
  problems hides somebody's report, which §14.3 names as the worse mistake.
- The model's original answer is kept in the event, so an overruled one is
  visible. No confidence number is recorded.
- **The step that picks a tool is never given a resident's words.** The function
  that asks for it has no parameter that could carry them. Only the last step
  reads descriptions, and nothing follows it but the check above.
- Tool arguments are bound by the server from policy and earlier results. The
  model never supplies an id, a coordinate or a radius.
- The resident is told nothing about the agent: its events disclose `{}`.

## Consequences

- Hostile text **cannot change which tools run**. It **can still sway the
  recommendation**, because comparing descriptions is the job. That is measured
  over 48 hostile runs and published with the score, not claimed as solved. The
  facts check limits it, and a person decides.
- The reasons are less expressive than a paragraph. A reason a reviewer needs and
  cannot find is a new list entry, with its own rule.
- §12.4's payload shape is not met literally. This record is the deviation.
