# Plan: Tool Signal Standardizing and Plan Routing

Spec: docs/superpowers/specs/2026-12-04-tool-signal-standardizing-and-plan-routing-design.md (approved 2026-12-04)

## Components & dependency order

1. tool-signal (P1 code): shared `status` discriminant in `tools/{search,download,aws}/contracts.py`; `_plain_text` sanitize (lone surrogates → replacement, no raise) in `tavily.py:38-42`; verify mapping chain `definitions.py:214-215` → `gateway.py:488-510` → `gateway.py:875-893` keeps `ToolFailure.code`; retry guard `reasoning.py:270` must not fire on `succeeded`.
2. tool-guide (P1 docs): "Tool result contract" subsection in `docs/development.md` (status vocabulary, sanitize-vs-raise rule, envelope snippet).
3. plan-routing (P2): pin the `interpret`/system-prompt template file (open question 2); add forced reasoning block (complexity assessment) → `cursor["stage"]="task"` iff multi-step; `route()` (`conversation_graph.py:245-257`) unchanged in shape.

## Parallel vs sequential

- Wave 1: architect scout (pin prompt-template anchor; ≤8 reads, spec already names most files).
- Wave 2 (parallel, disjoint Writes): implementer-1 contracts+sanitizer (tools/*), implementer-2 guide doc (docs/development.md), advisor (research: pydantic Literal discriminant pattern + run affected-test selection; NO repo Writes).
- Wave 3 (sequential, depends on scout anchor): implementer-3 interpret/prompt reasoning + routing.
- Phase 3: reviewer audit of unified diff vs #S + spec success criteria.

## Risks & mitigation

- Envelope change breaks callers: grep every consumer of `SearchToolResult`/`SearchObservation` before editing (ponytail scope).
- Sanitization policy: chose `errors="replace"` per approved assumptions; lossless escape listed as upgrade shortcut.
- P2 prompt edit could regress simple-question routing: guard with answer-route test (0 plan rows).

## Verification checkpoints

- After Wave 2: `run_selected_tests.py tests/test_search_tavily.py tests/test_agent_tool_loop.py` (affected modules) green.
- After Wave 3: routing tests (multi-step ≥3 plan steps; simple → answer, 0 plan rows).
- Final: `--full-lane` credential-free acceptance gate before merge/PR.
