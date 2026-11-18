# Evidence Chain — Tasks 9–11 Failure Journey Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect the three reviewed-but-unconnected Task 9/10/11 pieces into one production path: a known Python sandbox failure becomes a typed `PythonExecutionReportV1`, a durable evidence artifact, a published failed tool result, and an identical replay/reload — qualifying parent **Checkpoint C**.

**Architecture:** Reuse the reviewed report contract (`sandboxes/reports.py`), sanitizer (`sandboxes/diagnostics.py`), source-lineage machinery (`sandboxes/source_versions.py`, alembic 041/042) and codec (`execution/python_publication.py`). Add the missing production wiring: report binding at the v6 tool boundary, operation-idempotent source capture before dispatch, and durable publication + replay through the gateway. No legacy adapter layer.

**Tech Stack:** Existing Python, SQLAlchemy/Alembic, LangGraph, artifact storage and sandbox HTTP client (synthetic transport for journey tests).

**Spec:** [Scope addendum](../specs/2026-11-14-agent-v6-reuse-v5-scope-addendum.md) and [parent design](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md) §9–§11.

**Parent:** [Planning V2 Tasks 9, 10, 11 and Checkpoint C](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md#task-9-preserve-typed-sandbox-completion-and-bounded-sanitized-diagnostics).

**Status:** User approved execution on 2026-11-17 (subagent-driven: implementers on the session's own model `qwen3.8-flash-next-coder-iq1_m`, reviewers `opencode/beam-free`, exactly one subagent at a time). All units E1–E4 CLOSED at head `76c7c96` (chain `6323a44`→`2b7d8d0`→`7464e0b`→`f110873`→`1690d37`→`76c7c96`); final whole-subplan review READY TO MERGE with no fix wave; credential-free full-lane floor coordinator-reproduced at head: 2,671 passed / 2 skipped / 0 failed. Checkpoint C qualified credential-free; integrated-PostgreSQL journey recorded as carried open gate.

## Global Constraints

- Reuse working planning/execution/verification behavior; rewrite interfaces as needed. No backward-compatibility requirement.
- Keep v6 disabled: `planning_v2_enabled` stays default `False` (`config.py:33`); tests monkeypatch the gate only.
- `runs/tasks/v6_clock.py` stays untouched; no new `RETRYABLE_ERROR_CODES`. Task 12 accounting wiring (active-time, grants, settlement) is OUT of this sub-plan; failure paths must not require `v6_clock`.
- No new Alembic revision unless proven necessary: alembic 041 already provides attempt-level `source_version_id` + `diagnostic_artifact_id`/`diagnostic_digest` pointers (`alembic/versions/041_python_source_lineage.py:111–131`). Verify at implementation before even proposing one.
- Every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`. PostgreSQL tests ONLY via process env `TEST_POSTGRES_URL` (UUID-owned schemas, authorized disposable endpoint); credential tokens NEVER appear in tracked docs, reports or commit messages (`git grep <token> <head>` must be empty at every unit head).
- No row lock spans artifact/provider/sandbox I/O; commit authority changes in short owned transactions (reuse `capture_source_version`'s claim lock, do not widen it).
- A failed run is never marked succeeded: accepted `output_artifact_ids` stay empty on failure; `provider_unavailable` is reserved for actual infrastructure failure only.
- Diagnostics stay bounded (256 KiB combined stdout/stderr, 16 KiB model envelope); redaction is best effort — unavailable/failed redaction drops diagnostics (`diagnostics_available=false`) without erasing known completion/exit certainty.
- Report artifact body excludes its own artifact ref/digest; attach the evidence ref in the published envelope after hashing (no self-referential digest).
- No live/paid calls, production migration, push or merge.
- Each unit: RED → minimal change → GREEN → local commit → independent review; record exact commands/results and unresolved gates.
- Dispatch policy (user, recorded in SDD guide): implementer and reviewer subagents both use the session's own model; exactly ONE subagent at a time.
- Commit discipline: explicit paths on `git add` / `git commit --`; message from a fresh `/tmp` file scanned with `rayloc scan` (0 findings); never `-A`/`-a`/amend.
- Lane floors are re-measured by the coordinator at each unit head; full-lane credential-free run must never regress below the recorded floor + this unit's new tests.

## Chain state at head `c348dc9` (verified 2026-11-17)

| Chain piece | Already in place | Missing (this sub-plan adds it) |
| --- | --- | --- |
| Typed report (Task 9) | `PythonExecutionReportV1`, `bind_python_execution_report` (`sandboxes/reports.py:213`), `model_failure_envelope`, `observe_python_process` (`:303`) | Production producer: `sandboxes/python_tool.py:497–503` still collapses every known failure to `ProviderError("provider_unavailable")` |
| Source lineage (Task 10) | `capture_source_version(context, claim, *, operation_id, task_id, step_id, source, parent_source_id, reason_digest) -> SourceVersionRef` (`sandboxes/source_versions.py:198`) with claim lock + live-DB-clock checks; attempt pointers in alembic 041/042 | Zero production callers — `python_tool.py` never captures before dispatch |
| Publication (Task 11) | Codec `encode_python_report`/`decode_python_report` (`execution/python_publication.py:58/:81`); gateway success publish `project_published_result` (`execution/publication.py:617`) | `publish_python_report` absent; capability error mapping carries only `safe_failure_code="provider_unavailable"` (`capabilities/definitions.py:119/598/721/774`) |

## Units

| Unit | Scope | Depends on | Status |
| --- | --- | --- | --- |
| E1 | v6 typed failure report at the tool boundary (Task 9 residual) | — | CLOSED `2b7d8d0` |
| E2 | Production source capture before dispatch (Task 10 residual) | — | CLOSED `7464e0b` |
| E3 | Durable publish + replay of failed evidence (Task 11 residual) | E1, E2 | CLOSED `1690d37` |
| E4 | Checkpoint C journey qualification + lane floors | E1–E3 | CLOSED `76c7c96` |

Do not mark parent Tasks 9–11 or Checkpoint C complete because a single unit passes. Update this table and the ledger in the same change as verified progress.

### Unit E1 — v6 typed failure report producer

**Files:** modify `sandboxes/python_tool.py` (v6 result path, ~`:494–503`), `sandboxes/reports.py` (add `PythonToolFailure(Exception)` carrier exposing `.report`, `.observation`, `.source: SourceVersionRef | None`); test `apps/api/tests/test_python_execution_reports.py`.

- [ ] **1. RED tests** (route-level, gate monkeypatched, synthetic client): `test_v6_known_failure_binds_typed_report` — observed `KeyError` run: exit `1`, report outcome `python_exception`, findings include `"KeyError"`, backend-bound task/step/attempt identity via `bind_python_execution_report`, and the generic `provider_unavailable` text is gone. `test_v6_infrastructure_failure_keeps_infrastructure_outcome` — pre-dispatch sandbox unavailable: outcome `infrastructure_failed`, `provider_unavailable` retained, known completion certainty preserved, no fabricated program exception. `test_v6_zero_exit_missing_chart_is_output_invalid` — outcome `output_invalid` naming `"chart.png"`, empty accepted outputs.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_python_execution_reports.py`.
- [ ] **3. Implement:** at the v6 boundary, replace the blanket `ProviderError("provider_unavailable")` with: `observe_python_process(result)` → on known failure (`exit_code != 0` or `output_findings`) raise `PythonToolFailure` carrying the backend-bound report; `infrastructure_error`/uncertain dispatch keeps the existing infrastructure outcome path. Capability result/error mapping must surface typed failed payloads without marking them succeeded.
- [ ] **4. Verify GREEN:** focused tests plus unchanged sanitizer/sandbox output-safety tests green; coordinator re-runs focused set and full lane; commit `feat: bind typed python failure reports at v6 boundary`.

### Unit E2 — production source capture before dispatch

**Files:** modify `sandboxes/python_tool.py` (before sandbox dispatch), `sandboxes/source_versions.py` (only if a thin route helper is required); extend `apps/api/tests/test_python_source_versions.py`.

- [ ] **1. RED tests:** `test_v6_capture_allocates_series_once_per_operation` — dispatch allocates `analysis_v2` exactly once for the operation, parent `analysis_v1`, exact digests, attempt carries `source_version_id`. `test_v6_replay_reuses_source_ref_no_new_version` — authorized replay of identical bytes references the same source ref, no phantom version. `test_v6_interrupted_capture_blocks_dispatch` — storage failure on capture blocks dispatch and reconciles; never dispatch missing bytes.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_python_source_versions.py`.
- [ ] **3. Implement:** call `capture_source_version` with the live claim + operation/task/step identity before dispatch; source allocation/ready state precedes dispatch; preserve existing artifact reserve/stage/publish/reconcile behavior; reuse the module's claim lock and live-DB-clock checks, do not widen lock scopes across sandbox I/O.
- [ ] **4. Verify GREEN:** focused tests plus concurrent-allocation and mismatched-replay-bytes cases from the existing module stay green; commit `feat: capture python source lineage in v6 dispatch`.

### Unit E3 — durable publication and replay of failed evidence

**Files:** implement `publish_python_report(db: Session, *, claim: Claim, operation_id: UUID, observation: PythonProcessObservationV1, source: SourceVersionRef) -> PublishedToolResult` in `execution/python_publication.py` (parent plan Task 11 signature); modify `execution/gateway.py` (catch `PythonToolFailure` on the invoke path, `:199` region), `execution/publication.py`, `execution/projections.py`, `capabilities/definitions.py` (typed failure codes `python_exception`, `python_process_failed`, `python_output_invalid`; `provider_unavailable` only for actual infrastructure failure); extend `apps/api/tests/test_python_failed_publication.py`.

- [ ] **1. RED tests:** `test_failed_report_survives_publication_replay_and_reload` — equal outcome/exit/source/report digests and excerpt across ledger, transcript and reload; `test_failed_outputs_are_not_accepted_deliverables` — accepted outputs empty; report retained as evidence artifact, not `output_artifact_ids`; `test_failed_tool_message_contains_actionable_diagnostic` — message names `"KeyError"` + source ref, never generic unavailable copy.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_python_failed_publication.py`.
- [ ] **3. Implement:** retain sanitized diagnostic artifact via existing immutable artifact storage, then atomically publish operation/attempt status, `diagnostic_artifact_id`/`diagnostic_digest` + `source_version_id` pointers (alembic 041 columns), report envelope + digest, reservation release and event/outbox intent. Artifact body excludes its own ref/digest; attach evidence ref post-hash in the envelope. `decode_python_report` reload handles schema 1; legacy Python success decoder stays available. Never retain raw provider HTTP bodies or sanitize away a known process failure.
- [ ] **4. Verify GREEN:** focused tests incl. byte/publication commit gaps, quota/storage blockers, stale lease, malformed persisted report, legacy success reload; commit `feat: publish failed python evidence for replay`.

### Unit E4 — Checkpoint C journey qualification

- [ ] **1. Qualify Checkpoint C** per parent plan: actual maintained `OpenSandboxClient` + gateway with synthetic HTTP transport demonstrates retained failure/source identity and identical reload — not selector stubs. Journey mirrors the 8F pattern: one baseline failed journey test + compiled-refusal variants (uncertain dispatch stays `infrastructure_failed`; storage-blocked capture refuses dispatch; failed outputs never accepted).
- [ ] **2. Sanitizer + unchanged sandbox output-safety tests pass** at the same head (rayloc pinned version unchanged).
- [ ] **3. Floor reproduction:** credential-free full lane ≥ 2,656 passed / 2 skipped / 0 failed plus this sub-plan's new tests; PostgreSQL evidence: reuse the existing UUID-owned-schema lineage tests; if an integrated PG publication journey is blocked, record it as a carried open gate rather than claiming closure.
- [ ] **4. Review:** independent whole-subplan review at the final head (merge-grade with fixes, then scoped fix-wave re-review), matching the Task 8 precedent.

## Carried items

| Item | Owner | Status |
| --- | --- | --- |
| Public API/UI projections beyond the tool-message excerpt | Parent Task 17 | Open — do not expand UI scope here |
| Reservation charging/settlement beyond failure-path release (active-time, grants) | Parent Task 12 / blocker 2 | Open by design |
| Assess-refresh-after-known-failure loop | Parent Task 14 / blocker 4 | Open — consumes this chain once closed |
| Ambient `__context__` inspectability caveat from Task 11 review | Carry forward as known-boundary note | Recorded |
| Integrated PostgreSQL Checkpoint C journey (credential-free journey qualified; PG/integrated siblings excluded) | Ledger ruling at E4 — carried OPEN gate, parent Checkpoint C wording does not demand PG | Recorded open, not closure |

## Review Focus

- Failure is never success; accepted outputs empty; `provider_unavailable` only for real infrastructure failure (E1/E3).
- Replay of the same operation re-binds/reuses without new versions or duplicate artifacts (E2).
- Published envelope digests exclude self-reference; reload reproduces outcome/exit/source/report digests and excerpt (E3/E4).
- No row lock spans sandbox/artifact I/O; capture keeps its short claim-locked transaction (E2).
- Bounded diagnostics and best-effort redaction unchanged from Task 9 review (E1/E3).
- Credential hygiene re-checked at every unit head (`rayloc scan --staged`, 0 findings).

## Execution handoff

Awaiting user approval: approve execution of this plan in this worktree (units E1→E4 in order), then record approval in the Status line and run units per subagent-driven-development (one subagent at a time, session's own model for implementer and reviewer per recorded policy).
