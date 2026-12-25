# Brief: Investigation Agent, first slice (Phase 16)

**Status:** draft, awaiting approval · **Date:** 2026-12-24 · **Covers:** B-16.1 to B-16.8, for one trigger

## The job

When the duplicate check cannot decide (`AMBIGUOUS_DEDUP`), a reviewer gets numbers and no help. The agent looks into the case first and leaves a recommendation beside the frozen evidence: **same problem**, **different problem**, or **cannot tell**, with its reasons and every step it took.

It never merges, closes or reroutes anything.

## Scope

**In**

- **When it runs.** The review item is raised at once, as today. The agent runs afterwards in its own task, so a crash cannot lose a report, and no database transaction stays open while a model thinks.
- **Two read-only tools**, each with a typed schema, permission, timeout and budget:
  - *Location history:* nearby clusters and their reports. The review evidence often does not name the near miss, so the agent has to find it.
  - *Map distance:* nearest road and nearest school or hospital, from the existing cache only.
- **A state machine** in which the model picks the next tool from an allowed list, based on the last result. The server supplies ids and coordinates, never the model.
- **An event for every step**, holding the inputs, the result and the model's choice.
- **A fixed scenario set** that scores decisions, and a set of hostile resident texts.
- **The trace on the console's review screen.**

**Out**

- **Merging two clusters (G6).** Delivery phase D4 owns it. By the time a reviewer looks, the report usually has its own work order, so a merge must also reconcile two jobs. The screen will say that a decision records a judgement and merges nothing.
- **"Ask for another photo" (G16).** Residents have no channel that reaches them.
- **Other triggers**, such as low-confidence classification.
- **Nearby utility lines.** The blueprint mentions them, but the map cache holds only roads and amenities.

## Decisions to approve

1. **Leave LangGraph out, against the plan.** Its docs say replay re-executes the nodes after a checkpoint, model calls included. Our gate needs replay from the event log alone, so we would write that part anyway. It would also add a second state store and new packages, including `langchain-core` and `langsmith`. A small state machine over our own log does the job. This gets an ADR.
2. **Keep `llama3.1:8b`.** It is already on this machine, and the setting can change it later. Ollama can be given a JSON schema for the reply; we still validate every reply ourselves.
3. **Reasons come from a fixed list, not free text.** The log is permanent, and whether staff may read a resident's words is undecided (G19). Free text could quote them.
4. **The step that picks tools never sees resident text.** Only the final step does. Hostile text then cannot redirect tools. It could still sway the recommendation, so we measure and publish that.

## Gate

Run as a script against a running stack.

| Phase 16 clause | In this slice |
|---|---|
| Replayable step by step from the event log alone | Yes, with the model and the tools' tables out of reach |
| Ollama down or tool timeout goes to human review with `system_degradation`, never a hang | Yes, both cases forced |
| Hostile text cannot redirect tool calls | Yes, for these two tools |
| Prompt or model change accepted only on a measured improvement | Yes: a changed prompt or model fails the check until a new score is published |
| End to end within 90 s | Only with a live model run on this laptop |

No clause is dropped. If the live run does not happen, the 90 s clause and the real model's scores are reported as **not measured**. CI uses a fake model, which proves the wiring and not the judgement.

## Risks

- **Memory.** 1.7 GB was free on 2026-12-24 with other stacks running. A live run needs approval, and possibly something closed first.
- **Speed.** Loading the model cold may use much of the 90 s. Each call and the whole run get a hard limit; past it, the case stays with the reviewer.
- **Weak evidence.** Text similarity does not separate real duplicates from false ones, and map distance adds little. "Cannot tell" may be common. The score is published either way.
- **Undue trust.** A reviewer may follow a wrong recommendation. The screen shows it as advice, with its evidence, and a wrong "same problem" is scored as the worse error.
- **Parallel work.** Other branches may touch the event catalogue and ADR numbers. ADR 0083 is taken.
