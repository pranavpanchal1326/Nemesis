"""The Investigation Agent (Phase 16), first slice: the unclear duplicate.

When dedup cannot decide, a reviewer is asked at once and this package looks
into the case afterwards. It leaves a recommendation and never acts on one:
there is no code here that merges, closes or reroutes a report.

``machine`` is pure and decides what happens next. ``registry`` and ``tools``
read the database. ``model`` talks to Ollama. ``service`` writes the log.
"""
