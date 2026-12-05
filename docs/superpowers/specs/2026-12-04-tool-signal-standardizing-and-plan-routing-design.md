---
type: spec
summary: Standardize tool success/failure signals (P1) and force reasoned task-vs-answer routing (P2) for the v6 agent.
date: 2026-12-04
status: proposed
---

# Spec: Tool Signal Standardizing and Plan Routing

## Capability Map

| Module id | Responsibility | Depends on |
|---|---|---|
| tool-signal | Explicit success/failure envelope for every tool result (`search`, `download`, `aws`) consumed by the agent graph | — |
| tool-guide | Contributor reference in `docs/development.md` for implementing new tools without reintroducing P1 | tool-signal (documents its contract) |
| plan-routing | Reasoned intent classification: complex/multi-step requests get `cursor["stage"]="task"` → `draft_plan`; simple requests → `answer` | tool-signal (shared status vocabulary) |

Build order: tool-signal → tool-guide, plan-routing

## Objective

Fix two confirmed defects from the research of conversation `0ce5b2a7-d0db-4b93-ac60-54cd795dad8d`:

- **P1** — A successful Tavily call (populated results) raised `SearchToolError("invalid_response")` from `_plain_text`'s strict UTF-8 re-encode (`tavily.py:38-42`), the envelope carries no explicit success flag, and the retry guard (`reasoning.py:270`) spent 2 retries. This class of bug applies to **all** current tools; the signal/contract between tools and the graph must distinguish "call executed and returned data" from "call failed/errored".
- **P2** — `route()` (`conversation_graph.py:245-257`) only enters the planning lane when `cursor["stage"]=="task"`, which the intent step never set for multi-step requests, so the episode closed via `tool_graph.py:115 add_edge("tool", END)` with no plan (expected: 2.1 search → 2.2 fetch URL → 2.3 process → continue). Fix: force reasoning/thinking in the system prompt before routing, and let the agent realize whether a request is simple (answer) or multi-step (task).

## Assumptions (correct me now)

1. P1 fix = envelope gains an explicit discriminant (e.g. `status: Literal["succeeded","failed"]`) AND `_plain_text` sanitizes lone surrogates (`errors="replace"`) instead of raising on otherwise-valid payloads; error semantics (`ToolFailure.code`) stay unchanged.
2. "All current available tools" = `apps/api/src/openship/tools/{search,download,aws}/*contracts.py` families; the shared vocabulary lives in one module, not per-tool duplication.
3. P2 "forcefully use reasoning/thinking" = the system prompt requires a structured reasoning/assessment step before `interpret`/route emits a stage, not a new model or provider thinking-API flag.
4. Multi-step threshold is judged by the reasoning step (e.g. request needs external data + follow-up processing), not a hard-coded keyword list.
5. No database/schema changes; `TaskPlanV2`/`TaskStepV2` (`v6_contracts.py:461-488`) keep their shape.

## Tech Stack

- Python 3.x, LangGraph v6 orchestrator, pydantic v2 contracts, `uv` runtime (`apps/api/`).
- pytest via `scripts/run_selected_tests.py` (credential-free lane by default).

## Commands

```
Test (affected):  cd apps/api && uv run python scripts/run_selected_tests.py
Explain plan:     cd apps/api && uv run python scripts/run_selected_tests.py --explain
Narrow modules:   cd apps/api && uv run python scripts/run_selected_tests.py tests/test_search_tavily.py tests/test_agent_tool_loop.py
Postgres gate:    cd apps/api && uv run python scripts/run_selected_tests.py --pg-lane   # needs OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 + TEST_POSTGRES_URL
Acceptance:       cd apps/api && uv run python scripts/run_selected_tests.py --full-lane  # reserve for pre-push
Lint/format:      follow existing contributor checks in docs/development.md
```

## Project Structure

```
apps/api/src/openship/tools/search/contracts.py    → SearchToolResult/SearchObservation envelope (P1)
apps/api/src/openship/tools/search/tavily.py       → _plain_text sanitizer + raise path (P1)
apps/api/src/openship/tools/search/brave.py        → same envelope rules (P1)
apps/api/src/openship/tools/download/contracts.py  → download envelope parity (P1)
apps/api/src/openship/tools/aws/contracts.py       → aws observation parity (P1)
apps/api/src/openship/definitions.py               → SearchToolError code mapping (:214-215)
apps/api/src/openship/gateway.py                   → map_error/_fail_active (:488-510), mark_tool_failed (:875-893)
apps/api/src/openship/runs/nodes/reasoning.py      → retry guard (:270; dup repair.py:568)
apps/api/src/openship/runs/nodes/interpret.py      → stage decision for route() (P2)  [anchor to confirm]
apps/api/src/openship/runs/conversation_graph.py   → route() (:245-257, :255/:257, :611/:646/:671)
apps/api/src/openship/runs/nodes/planning.py       → draft_plan (:234) / publish_plan (:473) / save_plan (:515)
apps/api/src/openship/…/prompts*                   → system prompt with forced reasoning step (P2) [file to pin by @architect]
docs/development.md                                → "Implementing new tools" guide section (tool-guide)
apps/api/tests/                                    → new/updated pytest modules
docs/superpowers/specs/                            → this spec (committed)
```

## Code Style

One canonical envelope discriminant, pydantic-literal status; example of the target shape:

```python
class SearchToolResult(Protocol[SearchObservation]):  # tools/search/contracts.py
    status: Literal["succeeded", "failed"]
    observation: SearchObservation | None   # populated IFF status == "succeeded"
    failure: ToolFailure | None             # populated IFF status == "failed"; code stays "invalid_response" etc.
```

Naming: snake_case modules, `PascalCaseV2` contract classes, one status vocabulary shared by all tool families; minimal clear diffs, deletion over abstraction.

## Testing Strategy

- Framework: pytest via the repo launcher (`run_selected_tests.py`; default credential-free lane).
- Unit level: envelope discriminant tests per tool family (`succeeded` with populated results never yields `ToolFailure`; lone-surrogate payloads return `succeeded` with sanitized text).
- Graph level: `test_agent_tool_loop.py`-style tests assert a `succeeded` result does not enter the retry guard (`reasoning.py:270`).
- Routing level: a complex request (e.g. "search X then fetch and summarize top result") produces plan rows (`draft_plan` → `publish_plan` steps), while "what is OpenShip?" routes `answer` with zero plan rows.
- Doc level: `docs/development.md` section existence checked by the reviewer, not a test.

## Boundaries

- **Always:** stage before testing (`git diff --cached`); run affected tests before commit; keep boundary validation, security, and retry limits intact; update all callers/tests of changed envelopes.
- **Ask first:** changing `TaskPlanV2`/`TaskStepV2` shapes; adding dependencies; touching Postgres/schema layers.
- **Never:** commit secrets; weaken `superpowers` gates or test skips; remove failing tests; rewrite `route()` graph wiring beyond the stage predicate source.

## Success Criteria

- P1: `grep`-provable — every tool contract (`search`, `download`, `aws`) exposes the shared `status` discriminant; test suite: populated tavily payload (incl. lone surrogates) → `status="succeeded"`, `observation` set, `failure=None`, retry guard not entered; real errors still map to `status="failed"` + `ToolFailure.code` unchanged.
- P1-doc: `docs/development.md` gains a "Tool result contract" subsection (status vocabulary, sanitize-vs-raise rule, envelope snippet) referenced by the contributor guide.
- P2: system prompt requires an explicit reasoning block (complexity assessment: single-hop vs multi-step) before the stage emission; interpret sets `cursor["stage"]="task"` iff multi-step; test: multi-step request yields ≥3 plan steps (search/fetch/process) via `publish_plan`/`save_plan`, simple request yields `answer` route with 0 plan rows.
- Integration: `--full-lane` credential-free lane green; no new pydantic validation failures in `v6_contracts.py`.

## Open Questions

1. Sanitization policy for lone surrogates: `errors="replace"` (lossy, simple) vs JSON `\udXXX` escape round-trip (lossless) — pick one for review.
2. Where exactly the reasoning block lives (existing `interpret` prompt template vs new node) — @architect to pin the anchor during Phase 2 scout.
3. Should `brave`/`http`/`aws` tools get the same sanitize treatment now, or only the envelope parity (scope = all tool contracts, sanitizer only where `_plain_text` exists)?
