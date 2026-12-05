# Task list: Tool Signal Standardizing and Plan Routing

- [x] T1 tool-signal: add shared `status: Literal["succeeded","failed"]` discriminant to `tools/{search,download,aws}/contracts.py`; observation/failure mutually populated; keep `ToolFailure.code`.
  - Accept: grep-provable discriminant in all 3 contract families; existing error paths still `status="failed"`.
  - Verify: `run_selected_tests.py tests/test_search_tavily.py tests/test_agent_tool_loop.py` green.
  - Files: tools/search/contracts.py, tools/download/contracts.py, tools/aws/contracts.py, definitions.py:214-215, gateway.py:488-510/875-893.
- [x] T2 tool-signal sanitizer: `_plain_text` (tavily.py:38-42) sanitizes lone surrogates (`errors="replace"`) instead of raising on valid payloads; retry guard (reasoning.py:270) never entered for `succeeded`.
  - Accept: populated payload incl. lone surrogates → `status="succeeded"`, `failure=None`.
  - Verify: new pytest asserts sanitize behavior; existing `invalid_response` error tests still pass.
  - Files: tools/search/tavily.py.
- [x] T3 tool-guide: "Tool result contract" subsection in `docs/development.md` — status vocabulary, sanitize-vs-raise rule, envelope snippet, "new tool checklist".
  - Accept: reviewer-confirmed section exists and matches T1/T2 code.
  - Files: docs/development.md.
- [x] T4 plan-routing: forced reasoning block in system prompt/interpret step; `cursor["stage"]="task"` iff multi-step (search→fetch→process→continue); simple → `answer`.
  - Accept: multi-step request yields ≥3 plan steps via publish_plan/save_plan; "what is OpenShip?" → answer route, 0 plan rows.
  - Verify: routing pytest + `route()` anchors (:245-257/:255/:257) unchanged in shape.
  - Files: interpret/prompt template file (pinned by @architect), conversation_graph.py, planning.py anchors.
- [x] T5 acceptance gate: `--full-lane` credential-free lane green (3264 passed, 0 failed, exit 0; reviewer changes-requested resolved in 2 fix rounds + fixture preamble sweep).
