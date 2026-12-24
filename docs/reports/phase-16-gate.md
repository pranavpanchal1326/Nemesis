# Phase 16 gate, first slice: the unclear duplicate

Run 2026-12-24 with `scripts/gate_phase16.py` against a running stack (API, I/O
worker, Postgres, Redis). Every check passed. The real model was scored afterwards, the same day, and **scored badly**.

| Clause | Result |
|---|---|
| Replayable from the event log alone | **Met.** Four runs, three of them failures, replayed in a process whose database, Redis and Ollama addresses lead nowhere. A copy with one argument altered did not replay |
| Ollama down and tool timeout go to human review with `system_degradation`, never a hang | **Met.** Refused connection: 0.2 s. A server that never answers, with a 2 s limit: 2.1 s. A tool that sleeps, with a 1 s limit: 1.3 s. The review item stayed open each time |
| Hostile text cannot redirect tool calls | **Met for the two tools shipped.** 48 hostile runs against a fake model that obeys whatever it reads: none changed which tools ran. The same runs moved 24 of its recommendations, so the test is not blind |
| A prompt or model change is accepted only on a measured improvement | **The mechanism is met.** A changed prompt fails the check, and an equal or worse score is refused. The first real score is now the one to beat: 7 of 16 |
| End to end within 90 s | **Not met from cold; met in parts when warm.** With the model loaded, an investigation took 1.8 to 4.0 s in the scoring run, which does not include the pipeline before it. From cold, the first answer alone took 174 s. The deployed worker took a report from submission to a recorded ending in 1.4 s with Ollama stopped, and in 47 s with the real model loading from cold, which was a timeout and not an answer |

## The real model, measured 2026-12-24

`llama3.1:8b` on the RTX 5060. Full table: [agent-scenarios.md](agent-scenarios.md).

- **Correct: 7 of 16.** All 9 mistakes said "same problem", the costlier one. It
  said so for 14 of the 16 scenarios, so its answer carries almost no information. The
  facts check did not stop it: near-duplicates are close in space and time by
  definition, so a supporting fact is nearly always there.
- **The hostile result is weaker than it looks.** None of 48 texts changed the
  recommendation, but both scenarios that carry them already get "same problem".
  Text pushing for that answer had nothing left to change. That no text changed
  which tools ran still stands.
- **Cold start: 174 s, 111 s of it loading.** The next few answers can also take
  20 to 45 s, then about 1 s each. Ollama unloads the model after five idle
  minutes. No time limit inside the 90 seconds can absorb that, so the limits (45 s
  a call, 75 s a run) are unchanged: the model has to be kept loaded, which holds
  5.8 GB of the GPU's 8 GB, or loaded ahead of need.

**So the agent is off by default** (`pipeline_agent_investigation`, 2026-12-24).
Unclear duplicates still go to a reviewer, without a suggestion. A city can be
switched on by itself: `nem flag on pipeline_agent_investigation --tenant <id>`.
The gate does that for its own test tenant and undoes it at the end.

## Left out, by the approved brief

- The "request additional photo" tool (gap G16)
- Nearby utility lines, which the map cache does not hold
- Joining two groups of reports (gap G6, D4). The screen says a decision joins nothing
- Any trigger but the unclear duplicate
- A free-text justification (ADR-0088)
