# 0087 — The agent is a small state machine over our own log, not LangGraph

- **Status:** Accepted
- **Date:** 2026-12-24
- **Owner:** DATA
- **Blueprint:** §12.4, §24.1, §27.1; ADR-0002
- **Changes:** B-16.1, which named LangGraph

## Context

The plan named LangGraph over local `llama3.1:8b`. The gate asks for any run to
be replayed, step by step, from the event log alone.

LangGraph's own documentation says that replaying re-executes the nodes after a
checkpoint rather than reading their results back. Its checkpointer is also a
second store of what happened, beside the hash-chained log this product already
treats as the record. Version 1.3.6 (checked 2026-12-24) brings `langchain-core`,
`langgraph-checkpoint`, `langgraph-prebuilt` and `langgraph-sdk`, and
`langchain-core` brings `langsmith`.

This slice has four actions, two tools and at most three tool calls.

## Decision

- `nemesis.agent.machine` is a pure function over a `Ports` protocol. It decides
  what is allowed next, binds the arguments and checks the answer. A live run
  and a replay run **the same function** with different ports, and the replay's
  ports can only read recorded events.
- Each step is its own committed event. No transaction is open while the model
  is thinking.
- Ollama is called over HTTP with the client already in the project. No new
  dependency.
- The model stays `llama3.1:8b`. Ollama's docs do not say how strictly a reply is
  held to its JSON schema, so every reply is validated here.
- One investigation runs at a time, behind a Redis lock. Ollama answers one
  request at a time, and the worker's four slots also serve the safety queue.

## Consequences

- Graph features (parallel branches, sub-graphs, a visual editor) are not
  available. Revisit when a second kind of investigation needs branches this
  function cannot express clearly.
- A burst of unclear duplicates is investigated in turn. Reviewers do not wait:
  the review item exists before the agent is asked.
- A run whose worker died is never resumed. A sweep closes it as `abandoned`.
  Resuming would put two model sessions behind one recommendation.
