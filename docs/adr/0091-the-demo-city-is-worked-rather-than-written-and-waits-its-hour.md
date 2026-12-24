# 0091 — The demo city is worked rather than written, and waits its hour

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** PROD · QA
- **Blueprint:** §6 Principle #8, §21.2, §26.4, §44; ADR-0046, ADR-0083
- **Resolves:** the demo city showed 726 reports, none scored and none fixed

## Context

`nem seed-demo` provisioned a city and, with a flag, filed reports into it. It
wrote no routing rules, so no report became a job, and every public page said
nothing had been repaired. The browser tests filed into the same city, which by
December held more of their reports than its own.

A demo has to show a repair confirmed by the person who asked for it. The seeder
has one rule, in its own docstring: everything goes over HTTP through the real
handlers. `docs/reports/character-relief-gate.md` refused a seeded closure for
the same reason, that it would be a fabricated record in an append-only log.

Three things follow from keeping the rule:

1. The seeder cannot decide what a report is. The pipeline does.
2. "Nobody answered" is decided by the clock. The shortest window a policy
   accepts is one hour, and the default is 48.
3. Work is done by people. The seeder needs accounts with the roles the work needs.

## Decision

- **A new city is worked, not written.** `scripts/demo_city.py` files the
  reports, waits for the pipeline, then assigns, starts, photographs and verifies
  jobs through the endpoints the console and the field app call, as a department
  head, a zone officer and a crew for each firm. Residents answer from the device
  they reported with.
- **Only where the pipeline agreed.** A job is carried on only when the report
  was read as what its author meant. The others stay where the pipeline put them,
  so how many repairs there are can vary, and the command prints how many.
- **The demo city's window is one hour.** One repair is left unanswered and
  closes itself when the hour is up. The command says when, and until then the
  public pages count none. There is no option to hurry it.
- **A dispute stays disputed there.** The city's closure policy turns off
  automatic reopening, so the board has a disputed job to show.
- **The demo has a calibration of its own.** The platform's default settings gave
  most of these reports no category. Its two numbers were chosen on the demo's
  own texts, and the revision's change reason says so.
- **An existing city gets configuration and no reports**, unless `--reports`
  asks. A second run must not add a second day to somebody's city.
- **The browser tests have their own city** (`nem e2e-city`). Playwright starts
  the front end with that tenant whatever `.env.local` says, and with no such
  city the specs that need a stack skip.

## Alternatives rejected

- **Moving `expires_at` with SQL**, as `gate_phase15.py` does. A gate tests the
  sweep; a demo shows people a record, and this one would be false.
- **Waiting out the hour in the command.** Nobody would run it twice.
- **Keeping the tests in the demo city and cleaning up after them.** Reports are
  events in an append-only log. There is nothing to clean up with.

## Consequences

- `nem seed-demo` takes minutes, and needs `worker-ml` and Pillow. `--bare` needs
  neither, and is what the journey and the tests' city are made from.
- For the first hour, the count of unanswered closures is zero.
- A change of model or prompts can change how many jobs are carried on.
