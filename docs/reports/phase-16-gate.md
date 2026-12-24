# Phase 16 gate, first slice: the unclear duplicate

Run 2026-12-24 with `scripts/gate_phase16.py` against a running stack (API, I/O
worker, Postgres, Redis). Every check passed. Two things were not measured.

| Clause | Result |
|---|---|
| Replayable from the event log alone | **Met.** Four runs, three of them failures, replayed in a process whose database, Redis and Ollama addresses lead nowhere. A copy with one argument altered did not replay |
| Ollama down and tool timeout go to human review with `system_degradation`, never a hang | **Met.** Refused connection: 0.2 s. A server that never answers, with a 2 s limit: 2.1 s. A tool that sleeps, with a 1 s limit: 1.3 s. The review item stayed open each time |
| Hostile text cannot redirect tool calls | **Met for the two tools shipped.** 48 hostile runs against a fake model that obeys whatever it reads: none changed which tools ran. The same runs moved 24 of its recommendations, so the test is not blind |
| A prompt or model change is accepted only on a measured improvement | **The mechanism is met.** A changed prompt fails the check, and an equal or worse score is refused. **There is no real score yet to improve on** |
| End to end within 90 s | **Not measured with a model that answers.** The deployed worker took a report from submission to a recorded ending in 1.4 s with Ollama stopped, and in 47 s with the real model loading from cold, which was a timeout and not an answer |

## What was not measured

- **How good `llama3.1:8b` is at this.** `nem agent-score --accept` runs 16
  scenarios and the 48 hostile runs and records the result. Until then
  `backend/nemesis/agent/accepted_score.json` says `"score": null`.
- **How long a real answer takes.** In the run above the model was loading from
  cold and did not finish inside its 45-second limit. Ollama unloads a model
  after five idle minutes, so in a quiet city most investigations would start
  cold. The limits need setting from a measurement before this is relied on.

## Left out, by the approved brief

- The "request additional photo" tool (gap G16)
- Nearby utility lines, which the map cache does not hold
- Joining two groups of reports (gap G6, D4). The screen says a decision joins nothing
- Any trigger but the unclear duplicate
- A free-text justification (ADR-0088)
