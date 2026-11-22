---
type: spec
summary: Qualify persistent planning and repair through real PostgreSQL and JetStream, deterministic model fixtures, mounted browser journeys and a separately selected local GPT-6 Luna lane.
date: 2026-11-21
status: proposed-awaiting-user-review
---

# Task 19 — integrated continuity, crash recovery and browser qualification

## 1. Intent and authority

Prove that Tasks 1–18 form one working conversation: discuss and clarify,
approve an exact plan, execute Python, retain a known failure, diagnose and
correct it, independently verify the result, finish the run, restart, and use
the exact earlier artifact in a follow-up task. Crashes, duplicate delivery,
bounded execution and missing authority must not turn into duplicate effects,
lost context, inferred consent or fabricated success.

The primary service evidence is **real PostgreSQL and authenticated JetStream**.
Static model responses make the fault tests reproducible. An additional local,
on-demand lane may use **`gpt-6-luna`**, as explicitly authorized by the user.
Neither credentials being present nor ordinary test discovery selects live work.

Authority, in order:

1. User amendments recorded in section 2.
2. [Parent design](2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md),
   especially public behavior and required acceptance lanes, with the
   [reuse/scope addendum](2026-11-14-agent-v6-reuse-v5-scope-addendum.md).
3. [Master implementation plan](../plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md),
   Task 19, lane selectors and acceptance coverage.
4. [Task 18 close](../plans/2026-11-21-task-18-session-bootstrap-restore.md)
   and the [blocker ledger](../plans/2026-11-18-master-plan-blocker-ledger.md).

Baseline: code `4a4e3d1`, docs `70e255c`; credential-free API floor
**2,844 passed / 2 skipped / 0 failed**; web floor **45 files / 466 tests**;
Alembic head `planning046` with 46 revisions; production v6 gate disabled.
These are historical baseline measurements, not evidence for Task 19.

This is a proposed written specification. Approval permits implementation-plan
preparation, not automatic implementation, service startup or provider calls.

## 2. User decisions and explicit scope amendments

| Decision | Binding direction |
| --- | --- |
| 19-D1 — Service infrastructure | Set up and start the dev stack with `scripts/openship-stack -e dev --sandbox start`; copying the ignored `.env` from the main worktree is authorized. Use the stack as service infrastructure, not as a disposable application database. |
| 19-D2 — Test model boundaries | Retain static, request-checked model fixtures for deterministic regression and crash tests. Also support an explicitly selected local `gpt-6-luna` lane using the configured credentials. No automatic live calls, provider fallback or default CI live execution. |
| 19-D3 — Presentation | Wire the v6 runtime mount and correct 17B-1/17B-2 fixture and label semantics together. Extend Task 19's parent file scope to the necessary existing web types, stores and call sites. |
| 19-D4 — Public operation outcomes | The user authorized the operation-event emitter carried as 17A-6. Extend the shared projection and event/read/UI path together; an event without reload parity does not satisfy this decision. |
| 19-D5 — Exhaustion hardening | Include 18F-N1 cause-preserving projection handling, 18F-N2 database-enforced exhaustion-event uniqueness, and 18F-N3 zero-emission tests. One new revision, `planning047`, is proposed for the narrowly scoped index. Task 18's no-new-revision rule remains true for Task 18. |
| 19-D6 — Deferred work | Do not implement the corrupt-lane alpha tie-break, a new authorized-source-reuse mechanism, or cosmetic MIN-5 work. However, unselected carries cannot waive master-plan acceptance requirements: an unmet no-progress or grant requirement remains a blocking qualification gate. |
| 19-D7 — Acceptance boundary | Local real-model evidence is an explicit extension to the parent's non-live Task 19 scope. Task 20 retains its live acceptance journey, evidence review and explicit human acceptance. Production activation and Phase 7B unpause are not authorized. Task 21 is excluded. |

The public-contract and migration changes below are proposed details for review,
not claims that the user approved their exact implementation already.

## 3. Architecture and dependency rules

Use the maintained inbox, admission, worker, compiled conversation/task graphs,
model runner, gateway, publication, guarded saver, outbox and browser client.
No second scheduler, checkpoint engine, outcome ledger or qualification platform.

The main journey enters through application submission/decision doors. Model
fixtures supply transport responses, not validated plan rows. Application code
must parse the plan, obtain consent, capture source, dispatch, publish evidence,
evaluate completion and derive public projections itself.

| Dependency | Qualification owed here |
| --- | --- |
| Tasks 1–7 | One session/thread across bounded runs, ID-deduplicated history, correct new-input versus interrupt resume, fenced checkpoint/pending-write transactions, restart and durable waits. |
| Task 8 | Exact earlier artifact identity/digest and current permission checked through real input binding, gateway admission and staging. Inventory visibility is not authority. |
| Tasks 9–11 | Client-observed completion and sanitized diagnostics survive publication/replay; a correction creates a new source version; uncertain dispatch is never automatically repeated. |
| Tasks 12–14 | Monotonic lifetime accounting, independent verification plus output-reading satisfaction, bounded same-step repair, no-progress stopping and honest limiting dimensions. |
| Tasks 15–16 | Bound decision identity, grant consumption, terminal origin preservation, one successor across duplicate requests and crashes. |
| Task 17 | Shared read/event projections, mounted cards, truthful labels, hostile text inert and live/reload parity. |
| Task 18 | Compatible migrations, retention protection, archive suspension, coordinated restore and actual enforcement of inconsistency reports. |

Earlier narrow tests remain useful regression evidence but cannot substitute
for the composed journey. Production defects exposed by these tests require
focused fixes at the owning integration point, with RED evidence. An absent
prerequisite outside this scope blocks its gate and requires a reviewed scope
change; it must not be replaced by fixture-authored success.

## 4. Test lanes and selection

All commands below are planned interfaces, not claims that the new files exist.
Each service/provider lane is local and opt-in. Markers classify tests;
selectors authorize execution. Both are required.

| Lane | Test entry | Marks | Selector |
| --- | --- | --- | --- |
| Credential-free | `apps/api/tests/test_planning_v2_journeys.py`; selection tests in `test_planning_v2_lane_selection.py` | No service/provider marks | None |
| PostgreSQL | `apps/api/tests/integration/test_planning_v2_qualification_postgres.py` plus the applicable maintained checkpoint/ownership/continuation/restore modules | `postgres` | `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1` |
| JetStream | `apps/api/tests/integration/test_planning_v2_jetstream.py` | `postgres`, `jetstream` | `OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1` |
| Deterministic full-stack | `apps/api/tests/full_stack/test_planning_v2.py`, invoking the browser entry below | `postgres`, `jetstream`, `full_stack` | `OPENSHIP_FULL_STACK_PLANNING_V2=1` |
| Browser | `apps/web/tests/full-stack/planning-v2.spec.ts` | Dedicated Playwright full-stack project | `OPENSHIP_FULL_STACK_PLANNING_V2=1` |
| Local real-model services | `apps/api/tests/live/test_planning_v2_services.py` | `provider_live`, `postgres`, `jetstream` | `OPENSHIP_LIVE_PLANNING_V2_SERVICES=1` |

Each row's selector is sufficient for that row; the live row does not also
require selecting the deterministic rows. It must nevertheless validate all
services it uses, including the actual sandbox for its repair scenario.
The Task 20 selector `OPENSHIP_LIVE_PLANNING_V2=1` remains separate and does
not select this Task 19 lane.

- Unselected service/provider tests skip before connections, lane-specific
  credential resolution, subprocess startup or sandbox requests. Normal
  canonical runs deselect them.
- Selected missing prerequisites fail before work; no conditional skip earns
  qualification. Supplying a URL or `.env` alone selects nothing.
- Default marker exclusions remain `not postgres and not provider_live and
  not full_stack and not jetstream`. Verify existing default collectors and
  scripts honor those exclusions; update only the selection wiring needed.
- Selected browser tests fail for absent harness configuration. Do not copy
  the precedent's quiet skip for missing browser accounts into the new lane.
- Credential-free subprocess tests prove selection behavior with poison
  network/process hooks: ordinary discovery must not touch external services.

### 4.1 Deterministic model and source fixtures

Extend the existing `tests/fixtures/planning_v2/` data and reuse the provider
transport fixture pattern. Responses cover ordinary chat, clarification,
planning, assessment/diagnosis, corrected source, satisfaction and reporting.
Match stage, scenario and expected request facts; reject unexpected extra calls,
wrong history and exhausted scripts. Do not advance a script merely because
some request occurred.

Only external model/source/sandbox wire responses may be synthetic in the
credential-free lane. Maintained clients, gateway, graph, publication and
validators remain exercised. PostgreSQL/JetStream fixtures must use the real
services for the state/delivery facts being asserted. Full-stack uses the actual
sandbox and controlled source bytes. No fixture inserts a successful operation,
verified verdict, checkpoint receipt, allowance grant or final image as the
asserted outcome. Setup may create accounts and initial input artifacts.

### 4.2 On-demand GPT-6 Luna lane

Resolve the exact `gpt-6-luna` profile from local configuration using maintained
provider selection. Do not guess an endpoint, credential name or model alias.
Honor `tests/live/qualification.py`: this model's tool qualification requires
`tool_call_reasoning_effort=none`. Validate the selected profile's actual
capabilities and credentials, and disable fallback profiles.

Use real model transport, PostgreSQL, JetStream and an actual sandbox for a
bounded repair/restart/follow-up scenario. Controlled input or defective initial
source may provoke failure; diagnosis/correction must then come from the model,
not a static replacement response. Test assertions inspect committed evidence
and independently recomputed outputs, not exact model prose.

Harness ceilings: at most 32 provider requests per selected test invocation,
at most 4,000 output tokens requested per call, and at most 20 minutes elapsed.
Production task/operation limits still apply and may stop work sooner. Count
retries toward the request ceiling; no automatic test rerun, fallback or hidden
paid escalation. Reaching a ceiling fails with a bounded reason and preserves
evidence. These are execution bounds, not a promised monetary cost ceiling.

Before paid work, preflight service readiness, immutable sandbox profile,
model capabilities and budgets. Record model/profile identity, request counts,
configured bounds and provider usage when supplied. Do not record credential
values, credential-bearing URLs, raw provider traffic or private continuation.
Never contact the user-owned model server at `127.0.0.1:1212`.

This lane supplements deterministic fault evidence; it does not replace
controlled before/after-commit crash tests or constitute Task 20 acceptance.

## 5. Local service safety and reproducibility

Use the authorized `scripts/openship-stack` wrapper. Before startup:

1. Detect the configured container engine and an existing `openship-dev`
   project. The wrapper fixes that Compose project name; a second worktree
   is not automatically a separate installation.
2. Copy the authorized `.env` only into an ignored destination, preserving
   restricted permissions. Never print its content or blindly copy all local
   secrets. Validate required protected messaging/sandbox files through the
   wrapper; reuse valid files rather than rotating shared credentials.
3. Record existing resources and ownership. If startup would recreate
   unrelated containers, replace credentials, collide with ports or migrate
   a non-lane database, stop and request the specific additional permission.
4. Run the maintained readiness/preflight flow. `--sandbox` supplies
   infrastructure; it does not itself enable v6 or generated-code authority.
   A missing image requires explicit build selection, never hidden downloads
   or dependency installation by a test.

PostgreSQL qualification uses the existing lane-owned service and runtime-only
`TEST_POSTGRES_URL`, with a uniquely named disposable database per lane.
Do not target the dev-stack application database or production. If full-stack
processes run in containers, choose a reachable service address without changing
that database-ownership rule. Bound connection, lock, statement and subprocess
timeouts; dispose connections before dropping only the database created by the
lane. Never retain credential-bearing generated configuration in evidence.

JetStream may reuse the dev broker, using authenticated `TEST_NATS_URL` and
`TEST_NATS_AUTH_FILE` with mode 0600. Allocate an isolated installation/stream,
subject and consumer namespace under the existing topology conventions. An
authenticated broker alone does not prove namespace isolation: preflight its
permissions. Cleanup only lane-owned resources; never purge a shared stream,
delete shared consumers, stop unrelated containers or remove shared volumes.

Full-stack starts lane-owned API/worker/relay/browser processes and uses
ephemeral accounts, conversations, artifact roots and service namespaces.
Inject synthetic model configuration into those processes only. Do not let a
copied `.env` route a deterministic test to a real model. Enable v6 only in the
isolated test process configuration; source and ordinary stack defaults remain
disabled.

## 6. Public outcome parity and presentation prerequisites

### 6.1 Existing facts and corrected event identity

`execution/python_publication.py::publish_python_report` already commits a
`tool.failed` event with `exit_code`. The missing capability is not the absence
of any exit-bearing event: `PythonReportSummaryV1` omits completion/exit facts,
and `chat.ts` refreshes operation reads on tool events. An additional event
alone would lose those facts again after hydration or reload.

Successful Python outcomes use
`execution/publication.py::publish_python_result`; failed typed outcomes use
`execution/python_publication.py::publish_python_report`. Both paths, their
terminal replay checks and their current authority/locking are in scope.

Propose one current strict/frozen public **`PythonReportSummaryV2`**: retain the
existing report/operation IDs, status, error code, source/report links and
verification flag; add `completion_observed: bool` and `exit_code: int | None`.
Its internal schema version is 2. Enforce completion/exit consistency, preserve
unknown completion as unknown, and never infer exit zero from run success.
Read only the maintained validated result/report evidence. Update all current
Python-report readers and web types together; no parallel legacy adapter is
required by the scope addendum. Do not rewrite retained event history.

Add the registry entry `python.operation_outcome` with envelope
`{schema_version: 2, operation: PythonReportSummaryV2}`. Do not add an independent
exit/exception field assembler. Event and operation-read projections of the
same committed state agree field-for-field; later verification may advance a
summary, so reload compares the latest authoritative state, not an immutable
historical event to a newer verdict.

Emit only at a real v6 Python terminal publication transition, in the SAME
transaction as operation outcome, required artifact state and outbox notice.
One operation's terminal publication and replay produce exactly one outcome
event; two operations within one run produce two. A rolled-back publication
leaves none; refused/stale/cancelled-before-dispatch publication mints none.
Use operation identity and maintained row locking/replay checks, NOT run-level
uniqueness. Cover both competing publication and post-commit replay on real PG.
Do not add a new outcome table or grant clients event-write authority.
The new public envelope contains no owner/fence tokens, checkpoint or receipt
digests, raw argument bodies, provider-private continuation or unsanitized
diagnostics. Public artifact identities remain references, not download
authorization.

### 6.2 Mounted browser behavior

Wire `SessionStatus.vue` and the v6 props through the existing
`ChatView.vue`, `ChatStream.vue` and run-card call sites. Hydration, task grouping,
session identity and decision retry IDs use existing stores/API doors.
The new event must refresh/fold the same authoritative operation projection,
not leave a second card cache with different semantics.

Fix 17B-1/17B-2 without inventing allowance dimensions:

- Do not label `generation_attempts` as a repair-cycle execution denominator.
  Render `attempt N` when the public record has no truthful cycle total;
  render the existing cycle count separately. A new denominator field needs
  its own justified contract amendment rather than a fictional test fixture.
- Use real public allowance dimension names for capacity displays.
- `lastResult.grant_id` can confirm that result's grant, but allowance headroom
  cannot prove repair-grant existence or authorization. If no maintained
  public field proves its kind, show capacity neutrally or omit the label.
- Do not synthesize a grant from browser state, increment counters on clicks,
  infer consent from a typed “yes,” or let run success imply task verification.

Failed cards show exit/completion certainty and bounded sanitized diagnostics
through existing authorized evidence access. Source/report references are not
automatically verified deliverables. Preserve access controls and inert text;
if an earlier presentation pin suppresses required diagnostic evidence, record
and replace that narrow conflicting pin with the parent behavior, not a blanket
download-policy bypass.

## 7. Authorized repair-event hardening and schema change

### 7.1 18F-N1 — cause-preserving projection handling

The exhaustion emitter currently catches `TypeError`, `ValueError` and
`ValidationError` around the whole shared projection. Distinguish an explicitly
unsupported/foreign plan shape from genuine malformed v6 ledger data BEFORE
applying a compatibility-shaped suppression. Reuse validated plan identity and
version information; do not weaken the plan decoder.

For a genuine v6 projection fault, stop further dispatch and surface a bounded,
non-sensitive fault through the maintained error path. Do not silently report
successful exhaustion-event emission or mint a guessed summary. Known
unprojectable foreign rows still produce no invented event. Pin corrupt
hard-cap carrier and invalid v6-plan cases separately.

### 7.2 18F-N2 — narrow `planning047` index

Create `apps/api/alembic/versions/047_repair_exhausted_event_uniqueness.py`,
revision `planning047`, parent `planning046`. Add a conditional UNIQUE index on
`events(conversation_id, run_id, type)` WHERE
`type = 'task.repair_exhausted' AND run_id IS NOT NULL`, expressed for both
PostgreSQL and SQLite, and mirror the index in ORM metadata.

This protects the existing exhaustion-event key only. Do NOT cover all
schema-2 names, repeated session updates or Python operation outcomes.
Keep emission under the maintained conversation lock, rechecking the dedup
predicate after acquiring it; prove competing determinations converge to one
event and outbox notice without turning a duplicate into a worker crash.

Upgrade preflights matching duplicates and refuses with a stable, credential-free
reason, without deleting, rewriting or merging evidence. A failed preflight
leaves rows and the migration stamp unchanged. An empty database and a populated
`planning046` database upgrade successfully on both dialects. Old applied
revision bytes remain untouched. Downgrading 047 removes only the index, not
events; the existing deeper downgrade refusal protecting v6 rows remains.
Update current head assertions and runbook references to 047 in the same unit,
while preserving historical Task 18 evidence as 046-qualified.

### 7.3 18F-N3 — zero-emission boundaries

Exercise repeated-fingerprint and stale-assessment paths at maintained routing
doors; prove no exhaustion event/outbox notice, fresh model/tool dispatch or
extra charge. A missing input or earlier guard that prevents reaching the named
branch does not count as that branch's evidence. If the repeated-fingerprint
journey requires a new authorized-source-reuse behavior, report that prerequisite
as blocked; do not bypass source capture or expand reuse authority under a test.

## 8. Acceptance properties and evidence matrix

The implementation plan must bind each property to named tests, commands,
assertions, synthetic boundaries and evidence paths. These are required
properties, not claims that the current implementation already satisfies them.

| ID | Property and discriminating evidence | Required lane |
| --- | --- | --- |
| P1 | Discuss/clarify in FIFO order; approve exact plan identity; KeyError, diagnosis, new source, independently verified result, END, restart and blue-bars follow-up using exact prior artifact. A connected journey, not stitched success records. | Credential-free; full-stack |
| P2 | Two tasks retain shared admitted history but cannot borrow each other's execution/grant authority. Missing bytes, wrong digest and cross-user/project/session refs refuse before dispatch. | Credential-free; PG |
| P3 | Both guarded saver write paths reject expired/stale ownership, including expiry before takeover; pending writes, receipt and accepted head commit or roll back coherently. Two processes establish real competition. | PG |
| P4 | Kill/restart before and after checkpoint, pending-write, head, publication, outbox and decision commit. The accepted lineage and committed effects converge without stale writes or inferred consent. | PG; JetStream |
| P5 | Duplicate/out-of-order commands, stale transport generation, lost final-answer notice, wait acknowledgement and successor recovery use maintained consumer/worker/relay paths. Redelivery increases deliveries, not committed effects. | JetStream |
| P6 | Bound continuation after restart produces one successor/grant, preserves terminal origin, session/thread, cumulative usage and source/attempt ordering. Duplicate, stale, wrong-actor, expired or narrowed-policy commands add no authority. | Credential-free; PG; browser |
| P7 | Separate general execution and repair grants; exact linear allowance increments; usage/reservations never reset across runs. Real deployed loop ceilings and cycle bounds are tested, not silently widened in fixtures. | Credential-free; PG |
| P8 | Wrong mean despite zero exit/valid image stays unverified; missing aliases and unsupported checks remain honest; output-reading satisfaction consumes actual accessible output. Failed/skipped dependencies never confer verified completion. | Credential-free; full-stack |
| P9 | Three-attempt default, no automatic fourth, no-progress stop and exhausted-repair question; diagnostics/escalation require no extra inference. Uncertain execution is diagnosed, never automatically replayed. | Credential-free; full-stack |
| P10 | Long approval/clarification/repair waits survive worker/browser absence without active-time charges. Plain “yes” is not a bound decision; manual-tool outcomes serialize and import once. | Credential-free; PG |
| P11 | Full admitted history survives END/restart with no compaction/windowing. Context overflow retains input and prevents model dispatch. Private continuation never crosses incompatible bindings or public surfaces. | Credential-free; PG |
| P12 | Mounted live/reloaded session/task/operation cards agree on exit/error/source/report and current verdict; hostile diagnostics create no executable HTML. Labels use real dimensions and evidence, not fixture-only grant fields. | Web units; browser |
| P13 | Missing artifact/checkpoint bytes, receipt/head or frontier mismatch is audited and enforced before runtime execution. Actual restore/admission flow invokes the blocking helpers; no empty-thread fallback or automatic rebuild. | PG; composed runtime test |
| P14 | Routine retention and archive preserve the session thread/required evidence under the running workload. Coordinated restore keeps exact session/artifact identity; explicit delete remains coherent. | PG |
| P15 | Two Python operations in one run emit two operation outcomes; duplicate/concurrent terminal publication emits one per operation. Event and read share the V2 projection; rollback/refusal emits none. | Credential-free; PG |
| P16 | Exhaustion fault causes are not swallowed; narrow uniqueness holds under real contention; zero-event paths are genuinely reached. Migration fresh/populated/duplicate-refusal and old-byte checks pass. | Credential-free; PG |
| P17 | Default discovery/regression cannot contact services/providers. Selected missing credentials/profile/service/image/browser configuration fails before dispatch. Each lane's selector authorizes only that lane. | Credential-free selection tests |
| P18 | Selected local GPT-6 Luna scenario uses the real adapter and services within recorded limits, produces durable observed outcomes and independently checked results, with no fallback or raw-secret evidence. | Opt-in local provider |
| P19 | Repeated test runs clean only their own databases, streams, consumers, processes, accounts and artifacts; ordinary stack configuration and production gate remain unchanged. | Service preflight/teardown tests |

For crash evidence, specify the exact commit boundary and expected durable
before/after state. Use barriers/fault injection at real boundaries and process
termination where process death is claimed. Sleep-based timing or a helper
exception alone is not process-restart proof. Observe persisted ledger/outbox
and external-dispatch counters; zero model calls alone does not prove zero
tool effects. Preserve separate expected redelivery from forbidden redispatch.

The no-progress/fingerprint and cycle-grant rows are parent requirements.
The earlier selection of optional carries did not remove them. If maintained
doors cannot exercise them safely, Task 19 remains partially qualified with
the exact blocking owner; request a reviewed fix before claiming completion.
The alpha corrupt run/task tie-break remains separately deferred and documented,
not silently healed or declared closed.

## 9. Owned surfaces and scope containment

New test entries are listed in section 4. Extend, rather than replace, existing
data in `apps/api/tests/fixtures/planning_v2/`; add focused fixture/harness
helpers beside those tests where existing full-stack/provider helpers cannot
be reused without importing unrelated test execution.

Focused product scope amendments:

- `apps/api/src/openship/execution/{projections,reads,publication,python_publication}.py`:
  one current public Python projection and atomic terminal outcome emission.
- `apps/api/src/openship/events/{schemas,service}.py`: registry/decode/read
  integration for the authorized event; no alternative projection assembler.
- `apps/api/src/openship/runs/{task_graph,models}.py` and the single new 047
  revision: authorized exhaustion handling, locking and index metadata.
- `apps/web/src/types/`, existing API/event stores, and the existing
  `ChatView`, `ChatStream`, run-card, `SessionStatus`, `PythonOperation` and
  `TaskDecision` call sites/components: contract mirror, mount and truthful
  outcome/label behavior only.
- Existing restore operation/admission integration points only as needed to
  enforce P13; helper-only success is not an excuse to add an unused new door.
- Existing test selection/configuration and nearest unit/integration hosts
  needed to pin these changes; preserve current security/authority assertions.

Update `docs/operations/planning-v2.md`, `docs/validations.md`, master-plan
Task 19 progress/selector amendment and the blocker ledger. Do not broadly
rewrite previous evidence or mark Task 20/roadmap acceptance complete.
The implementation plan must resolve actual paths/callers and narrow each
unit's file ownership before dispatch; this list is not authorization to
reformat or refactor whole modules.

## 10. Verification and close criteria

Canonical credential-free API command, from `apps/api`:

```bash
env -u TEST_POSTGRES_URL \
  PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' \
  uv run python scripts/run_selected_tests.py --full-lane
```

Maintain at least the measured 2,844-pass baseline, exact two known skips,
zero failures and eight successful shards; new tests raise the floor. Every
pytest invocation includes the same ignore flag. No two full sweeps run
concurrently. Run Ruff and the web typecheck, unit and build commands; the
45-file/466-test web baseline must not regress through deletion or weakened
coverage.

Explicit service/provider command shapes, with credentials supplied privately
through process configuration, never command-line literals:

```bash
# apps/api
OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_planning_v2_qualification_postgres.py
OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1 uv run pytest -q -m jetstream \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_planning_v2_jetstream.py
OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/full_stack/test_planning_v2.py
OPENSHIP_LIVE_PLANNING_V2_SERVICES=1 uv run pytest -q -m provider_live \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/live/test_planning_v2_services.py

# apps/web, against the lane-owned full-stack harness
OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack -- \
  tests/full-stack/planning-v2.spec.ts
```

The implementation plan must additionally list the maintained PG checkpoint,
ownership, continuation, migration and restore regression modules required by
the parent; the new qualification file does not replace them. Reconcile any
selector differences explicitly rather than claiming an environment variable
changed an existing fixture that never reads it.

Record evidence by tested commit: commands/selectors, pass/fail/skip counts,
locked package/service/image versions, synthetic boundaries, injected fault
locations, durable observations, usage when available and remaining gates.
Never commit secrets, raw provider payloads, private continuation or
credential-bearing service addresses. Secret scans must distinguish reviewed
prose false positives from actual credentials; never weaken content to pass.

Each acceptance row gets a result and owner, not just a global green count.
Selected failures or required unrun service lanes keep their gates open.
Optional real-model execution is demand-driven: implementation can be complete
with its execution explicitly recorded NOT RUN; that is not real-provider
qualification and must not be shown as P18 passed. When selected on demand,
P18 must pass or retain its failure/blocker honestly. No flaky live rerun may
overwrite a failed deterministic gate.

Close the implemented scope only after independent review and final-head
regression evidence. Required P1–P17/P19 gaps prevent full Task 19 qualification;
an implementation-only or partial close must name those open gates explicitly.
The demand-driven P18 result is reported separately. The parent's final code subject remains
`test: qualify persistent planning and repair journeys`; docs close separately,
with the baseline/head change, live amendment, passed gates and remaining
limitations visible. No push or merge without separate permission.

## 11. Task 20 handoff and exclusions

Task 20 reuses these fixtures/harness assertions where appropriate but must
meet its own real-provider/source/sandbox requirements without synthetic
transport. A Task 19 local provider run may be cited with its exact boundaries;
it does not automatically satisfy all Task 20 criteria or human acceptance.
Keep `tests/live/test_planning_v2_journey.py` and its selector owned by Task 20.

Out of scope: production v6 activation, live providers other than the selected
GPT-6 Luna profile, arbitrary paid retries, new source-reuse authority, corrupt
lane tie-break healing, compaction, dynamic graphs, new schedulers, dependency
installation by generated work, historical compatibility adapters and roadmap
unpause. No Task 21 is introduced.
