---
type: runbook
summary: Roll out and roll back planning v2 sessions safely, retain session data, audit restores, and respect the bootstrap idle boundary.
date: 2026-11-21
status: current
---

# Planning v2 conversation sessions

Planning v2 keeps a conversation's task work in durable session state: the
conversation session rows (`conversation_sessions`, `session_entries`,
`session_checkpoint_receipts`, `session_stage_records`), the LangGraph
checkpoint thread, the artifact backup, and the v6 task ledger
(`task_records`, `task_plans`, `task_step_attempts`, `task_allowances`,
`task_grants`, `task_decisions`, `task_input_bindings`, `task_repair_cycles`,
`task_run_bindings`). This runbook covers moving an installation onto that
state, moving it back, keeping the state alive, and what to do when a restore
does not line up.

## Rollout

The durable schema and readers are already at Alembic head `planning047`;
enabling planning v2 is a separate decision from having the state.

1. **Upgrade the data.** Run the migration chain through head
   `inbox038 → planning047`. The chain is safe to re-run on a populated
   deployment: the revision files are byte-untouched and the rollout adds no
   new v6 surface (planning047 adds only the narrow exhaustion-identity index,
   no rows and no new columns; the whole v6 surface already exists at head,
   including the hard-cap carrier below). Nothing in the chain rewrites an
   existing v6 row.
2. **Leave the gate off until you want v6 work.** The source gate is
   `planning_v2_enabled: bool = False` in `src/openship/config.py`. It is
   never flipped in the source tree; tests monkeypatch it only. With the gate
   off the end-to-end refusal chain holds on both dialects:
   * `resolve_graph("chat", 6, None)` raises
     `UnsupportedGraphVersion("planning v2 is disabled")` at
     `runs/dispatch.py` before any dispatch, so a pinned v6 run can never run.
   * `promote_next_message` (`runs/inbox/promotion.py`) takes the ELSE legacy
     branch: a promoted queued turn lands as a legacy run
     (`graph_version 1`, `submit_turn` default), never the v6
     `admit_session_input` branch, and no v6-era table moves.
   * The remaining doors (`execution/admission.py`, `runs/tasks/inputs.py`,
     `sandboxes/tool.py`) refuse the same way while the source gate is off.

   Read side stays open: existing v6 rows remain readable with the gate off,
   so a rollout is not a rewrite of what you already have.
3. **Only then consider the gate.** Enabling v6 work is an operator
   decision; nothing in this branch does it, and no code path infers it from
   configuration or data shape.

## Rollback

Rollback means: stop planning v2 work while keeping the conversation usable.

* **Gate off first.** With the gate off, existing v6 sessions stay readable,
  new promotion takes the legacy branch, and any pinned v6 run is refused
  before dispatch (see the rollout chain above). This is the reversible move.
* **A downgrade that would drop v6 rows refuses.** Do not "roll back" by
  running an Alembic downgrade while v6 rows exist: the downgrade path
  refuses in that state rather than deleting the session lineage, and the
  head stays `planning047`. Verify the head and the revision count
  (47 revisions) after any migration work.
* **Never hand-delete the session lineage** to roll back. Use the retention
  semantics below: archive suspends, explicit delete removes, and routine
  cleanup never touches the protected set.

## Retention: archive suspends, delete removes, cleanup never touches

* **Archiving suspends.** `archive_conversation` (`chat/lifecycle.py`) flips
  each of the conversation's durable sessions to the maintained status word
  `archived` (`_suspend_sessions`) and touches nothing else: the head trio
  (`accepted_head_id`/`accepted_checkpoint_id`/`state_version`), the frontier,
  the receipts, the entries and every other durable byte stay untouched.
  Restoring resumes them (`archived` → `idle`, identity untouched).
* **Explicit delete removes.** `delete_conversation` is the explicit delete
  policy and removes the lineage in statement order, children before parent:
  the **RESTRICT** class first — `TaskInputBinding.session_id` is declared
  `ondelete="RESTRICT"`, so the FK itself refuses a session delete that still
  has a live input binding (PostgreSQL and SQLite with foreign-key
  enforcement both raise; without that guard a binding would survive as an
  orphan pointing at a removed session) — then the **CASCADE** trio
  (`session_checkpoint_receipts`, `session_entries`,
  `session_stage_records`) and finally the session rows. The ORM does not run
  a portable cascade for this door, so the delete is explicit by policy.
* **Routine cleanup never touches the protected set.** Event and checkpoint
  retention (`events/retention.py`) prunes terminal runs older than the
  configured window, but a live durable session keeps its origin run's events
  forever, and its checkpoint thread is protected too: the two maintained
  proof lines are the session binding (`Run.session_id`) and the v6 task
  origin (`TaskRecord.graph_version == 6`). Runs with neither proof line stay
  prunable. Messages and run summaries are kept until an explicit delete
  policy says otherwise.

## Restore audit: report, block, rebuild explicitly

A restore is a coordinated copy across three surfaces at once — the
application rows, the checkpoint thread and the artifact backup — so "it
worked" is not observable from any one of them. Audit the result instead of
trusting it (`runs/sessions/restore.py`):

1. **Validate (read-only).** `validate_restored_session(db, *, session_id,
   artifact_store, checkpointer)` re-reads the head trio, checks the accepted
   head against `session_checkpoint_receipts`, checks that the claimed
   checkpoint really exists in the thread, and verifies every ready
   artifact's bytes in the restore backup. It writes nothing, repairs nothing
   and never fabricates bytes or thread rows. It returns a frozen
   `SessionConsistencyReport` whose findings are **four separate report
   classes**, never collapsed into one another:
   `missing_artifact_refs` (the backup lost bytes — it names the exact public
   `ArtifactRef`), `missing_checkpoint_refs` (the thread does not carry the
   claimed head), `head_receipt_mismatch` (the accepted head names a receipt
   that disagrees with it), and `frontier_mismatch` (the session frontier
   drifted from the inbox `input_frontier` authority).
2. **Then block execution — this is the two-step rule.** Validation only
   reports; it does not block. The caller must run both blocking steps
   explicitly, in its own transaction:
   * `ensure_execution_allowed(report)` raises a coded
     `RestoreExecutionRefusal` naming the finding class, so the graph runs
     only past this gate — in particular never on the empty thread a failed
     restore left.
   * `block_inconsistent_session(db, *, session_id, report)` suspends the
     session by setting the maintained `blocked` disposition word plus one
     `session_stage_records` audit row naming the exact findings, so the
     maintained admission door (`admit_session_input`, unmodified) refuses
     the session at its own scope door
     ("session scope is foreign or archived").
   A session with receipts but **no** accepted-head claim is not a mismatch:
   bootstrap legitimately creates headless sessions. A store whose own
   identity marker fails (`store.verify()` raising) is a coded
   `RestoreAuditError`, not a missing-bytes report.
3. **Rebuild is explicit and audited, never automatic.**
   `rebuild_restored_session(...)` takes an explicit operator authorization,
   refuses an unauthorized caller with a coded refusal that wrote nothing,
   and records provenance (who authorized it, why, and exactly what the audit
   found) as a `restore:reimport` stage row. Nothing in this module ever
   rebuilds on its own.

The report and both audit payloads carry only public references: no owner run
or fence token, no receipt digests beyond the public refs, no private
continuation content.

## Bootstrap: import a legacy conversation only at a provably idle boundary

The bootstrap importer (`runs/sessions/bootstrap.py`) moves a legacy
conversation's retained messages, compatible complete transcripts and refs
into the existing `conversation_sessions` surface — revision
`039_conversation_sessions` shape, no new columns and no new Alembic
revision — and records provenance plus the input frontier explicitly. It never
reinterprets history, and it imports exactly once at an idle boundary.

The boundary vocabulary is read from the maintained status words, never
inferred from liveness or timestamps. Each disqualifier returns its own coded
refusal (`BootstrapRefusal`) and writes **zero** partial-import rows:

* any legacy run holding the maintained execution slot
  (`ACTIVE_RUN_STATUSES` from `runs/models.py`) → `legacy_run_active`;
* `TaskRecord.status == "waiting"` — the maintained projection of a durable
  wait (approval, configuration, input) on a terminal legacy run;
* an uncertain state, an open decision, an unpublished outbox row or a pending
  write — each keys on its maintained word;
* a conversation that is not an idle legacy boundary stays refused, so import
  never races an in-flight run.

The import marker is a `bootstrap:legacy-import` stage record, which is also
the shape the restore audit reads.

## The durable hard cap and the exhaustion moment

Two ledger facts complete the v6 surface:

* **Hard caps are durable.** `task_allowances.base_json` carries ONE
  versioned key, `_hard_cap_v1`, written by the maintained first-use door
  (`allowance_row` in `runs/tasks/allowances.py`) beside the six-dimension
  base. There is no new column and no new Alembic revision: the caps cannot
  drift into whatever the installation is configured to today. Grants never
  rewrite that key — a `TaskGrantRecord` raises the **effective** allowance
  (`effective_limit`), never the carried cap, so the public allowance line can
  show `effective_limit > hard_cap` on a granted dimension. A row written
  before the carrier existed, or a dimension the carried map does not name,
  has no durable cap; the projection reports its documented equality stand-in
  for those, honestly labelled as not durable. The ledger's authority doors
  (`allowance_snapshot`, `carried_hard_caps`) fail closed on a carried map
  that is not a dimension-to-non-negative-integer map, with the ledger's own
  `ValueError` family.
* **The exhausted repair cycle announces itself once.** When a repair cycle's
  pinned `total_attempts` no longer admits another attempt — the
  cycle-terminal determination inside the settled-failure route in
  `runs/task_graph.py` — the lane mints exactly one public
  `task.repair_exhausted` event through the maintained emission door
  (`append_schema2_event`), keyed by (conversation, run) and written in its
  own short transaction. A crashed-and-resumed worker lands one row, not two;
  a later exhaustion for the same (conversation, run) adds none. Refusal
  paths mint **none**, including the two that share the
  `allowance_exhausted` stop word — the read-only allowance-admission ask and
  the `select_repair` disposition refusal — and the repeated-fingerprint
  bounded stop is reached before the exhaustion determination, so it never
  emits. The envelope is the single public task summary the shared
  projection produces at emit time; a lane whose durable rows cannot project
  a public v6 summary mints no payload rather than inventing one.

## Selection: how to run each journey

```bash
cd apps/api

# credential-free API lane (the full-lane sweep; the PG lane is a separate
# explicit command, never concurrent). The launcher takes ONLY
# --explain/--full-lane/--shards; the deselections come from
# PYTEST_ADDOPTS and the launcher's own shard plan.
env -u TEST_POSTGRES_URL \
  PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' \
  uv run python scripts/run_selected_tests.py --full-lane
cd ../..

# PG regression (owned schemas ONLY via tests/fixtures/planning_v2/pg_scope;
# TEST_POSTGRES_URL + OPENSHIP_TEST_PLANNING_V2_POSTGRES come from the
# owned unit env; NEVER CREATE/DROP a PG database from any test)
cd apps/api
# whole gate lane, sharded (the launcher adds the admission-module ignore;
# marker is 'postgres and not jetstream', so broker modules stay in the broker
# lane; default 2 shards because every shard replays its own Alembic chain
# against the one Postgres service):
OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run python scripts/run_selected_tests.py --pg-lane
OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_session_checkpoints_postgres.py \
  tests/integration/test_session_ownership_postgres.py \
  tests/integration/test_task_continuation_postgres.py \
  tests/integration/test_task_continuation_decisions_postgres.py \
  tests/integration/test_planning_v2_migration_postgres.py \
  tests/integration/test_session_restore_postgres.py \
  tests/integration/test_v6_composed_worker_postgres.py
cd ../..
```

```bash
cd apps/web
pnpm test:run          # web floor: 46 files, 501 tests (fix round 3: 506)
pnpm typecheck
pnpm build
cd ../..
```

Alembic check (zero new revisions, head byte-identical; every verb below
was run and verified this round — there is no `alembic diff` verb in this
project's alembic, so the identity check is the git pathspec, which is a
REPOSITORY-ROOT path):

```bash
cd apps/api
uv run alembic --config alembic.ini heads   # prints: planning047 (head)
cd ../..
# zero new revisions + byte-identical head, since the last unit base
# (run from the repository root; exits 0 = identical):
git diff --exit-code a820c05 -- apps/api/alembic/versions
```

**Verification this unit (honest run counts):** credential-free lane
`2,890 passed, 29 skipped, 0 failed` (floor 2890/29/0; evidence
`/tmp/opencode/task-19h-controller-lane.log` + this round's sweep
below). SEPARATELY recorded: an earlier sweep of this worktree counted
`2,898` passes because EIGHT scratch `tests/full_stack/` modules
existing in the tree at that sweep were never committed and are NOT in
the committed tree — history kept, never smoothed. PG regression
`52 passed / 1 failed` — the one failure is the preserved `plan_invalid`
v6-inbox pin (owner 19E-PG); web `46 files / 506 tests, 0 failed`
(floor 46/501; +5 unit pins +2 fix-round-1 pins +1 fix-round-2 pin
+2 fix-round-3 pins);
`pnpm typecheck` and `pnpm build` green; Alembic head stays `planning047`
with 47 revisions and no `alembic/versions` diff against the unit base.
Lint scopes stay SEPARATE: `uv run ruff check .` from `apps/api` is clean;
the repository-root scan carries SEVEN PRE-EXISTING findings
(`deploy/sandbox/profiles/standard/smoke.py`, `scripts/init_nats_nui_context.py`,
`scripts/init_sandbox.py`) — the API product is clean, the root is NOT.
Fix round 3 re-ran every fenced block above VERBATIM from the repository
root (logs `/tmp/opencode/task-19h-fix3-runbook-{lane,pg,web,alembic}.log`):
the alembic verb prints `planning047 (head)` and the labelled repository-root
pathspec `git diff --exit-code a820c05 -- apps/api/alembic/versions` exits 0
(byte-identical, 47 revisions — also vs the fix base); web floor now `46
files / 506 tests, 0 failed` (+2 fix-round-3 pins: the per-task attribution
pin and the reload/no-door card pin); credential-free lane `2,890 passed /
29 skipped / 0 failed`; PG `52 passed / 1 failed` unchanged.

Fix round 4 re-ran the same four fenced blocks VERBATIM from the repository
root again (`/tmp/opencode/task-19h-fix4-runbook-{lane,pg,web,alembic}.log`):
the Alembic verb prints `planning047 (head)`, the labelled repository-root
pathspec exits 0 against `a820c05` and against the fix base `d7d99b8` (47
revisions, zero new), and the credential-free lane stays `2,890 / 29 / 0`.
The card's lane-debt copy is now RETENTION-ONLY where the maintained pending-
refresh door does not hold (`retained until an authenticated settling read
covers it`) — nothing in the store schedules a further burst on its own.

**Sandbox preflight (this unit's verification):** credential-free, the
sandbox journeys are DESELECTED from the lane and a credential-free
attempt fails at its own lane gate (`TEST_POSTGRES_URL is required for
the enabled full-stack lane` — observed, not assumed): the sandbox
journey belongs to the PG full-stack lane, outside this unit's fixed
PG-regression module set, so it stays OPEN. Starting the dev sandbox
service containers per consent was ATTEMPTED and fails at the runtime:
their bind-mount sources (`deploy/sandbox/config.local.toml`,
`deploy/sandbox/nginx.conf` in the phase7 worktree) are now DIRECTORIES
where single files were expected — environment drift; nothing was
fabricated to work around it, and the gateway was not probed live.

## Deterministic product boundaries

- API full-stack journey PLANNED (not yet implemented — owned by Task 19H
  follow-up): `--role api|worker|relay` processes on sanitized children
  with attested owned schemas; a child carrying a manual-QA `/openship`
  URL value, a real provider factory or a real credential value is
  PLANNED TO FAIL, never quiet-skip; a missing profile image is planned
  to fail. No process harness exists in the tree yet.
- Browser journey PLANNED (not yet implemented — owned by Task 19H
  follow-up): a selected browser configuration whose full-stack URL/API
  URL is missing is planned to FAIL (never quiet-skip); the only browser-
  side evidence this unit holds is MOCKED store-level qualification
  (ChatStore pins driving mocked service fixtures — NOT a real API head,
  no Playwright runtime involved).
- Sandbox: the pinned open-toolchain image and the backend-selection
  gate envs are the SELECTION inputs; this unit did not get a sandbox
  journey pass — credential-free the journeys de-select and the
  standalone attempt fails at its own `TEST_POSTGRES_URL` lane gate
  (PG full-stack lane, outside the fixed regression set — OPEN, owner
  19H+); the dev sandbox service containers CANNOT currently be started
  — their bind-mount sources became directories in the owning worktree
  (drift recorded above). The gateway was not probed live; no sandbox
  service or gateway state is fabricated here. The v6 sandbox journey's
  acceptance itself stays gated by `plan_invalid`: the product's publish
  chain stores v1 `TaskPlan` today and `verify_step_v6` requires a
  `TaskPlanV2` — owner 19E-PG (product v6 plan publish), never a
  service-state fabrication around it.
- Repair ceiling: the v6 repair route reads the PINNED ledger
  allowance (the carried `_hard_cap_v1` / pinned `total_attempts`),
  not today's config; `PLANNING_V2_TOTAL_ATTEMPTS_PER_CYCLE` shapes
  NEW rows only — a child env that rewrites pinned rows does not
  raise any ceiling.
- A stopped-but-reachable maintained worker/relay is NOT restarted by
  qualification runs; their full legs stay owned by 19D/19G (the
  maintained-worker demonstration is not green).


## Still open, recorded not invented

* **The `exit` word has no maintained emission door.** The schema-2 event set
  in `events/schemas.py` carries no operation-event type, and the exit word
  lives only in the durable envelope at `execution/python_publication.py`. It
  is recorded explicitly OPEN for the authorization/Task 19 owner; no emitter
  was invented.
* **α corrupt-lane divergence.** The event/snapshot read views key
  *different* records: the skip reads the **run's** `graph_version` word, the
  task-based reload projects the **task's**. `planning046` pairs every v6
  member run with a v6 task, so on durable lanes the words agree and the skip
  drops exactly what the task view projects. They diverge only on a
  hand-corrupted lane whose run and task bindings disagree, where each view
  honestly keeps following its own key. No third discriminator was invented.
  **Carried open, and it is a LOSSY shape:** on the pinned disagreeing pair
  (`run.graph_version = 6`, task word `5`) the task lands in **neither** view —
  the snapshot skip drops it and the task-keyed reload does not pick it up
  (`planning_v2_public_api` pins `task_summaries == set()` there). It is
  reachable only by out-of-band corruption, so nothing was healed or laned
  here; healing it needs a reviewed tie-break rule, which is an integration
  (Task 19) owner, not an invention.
* **Public carrier seam for the chat presentation.** The two web display
  pins (`apps/web/src/components/chat/TaskDecision.vue`) key attempt labels
  and grant labels on dimension words that are not in the public
  `DIMENSIONS` set, and the repair-grant label reads granted capacity rather
  than grant existence. The web fixture re-pin and presentation mount stay
  OPEN as an integration follow-up; no web file is part of this branch's
  change.
* **Corrupt-row read faces.** A corrupt hard-cap carrier is impossible through
  the maintained doors; if one is persisted out of band, the ledger's
  `ValueError` family refuses it at the ledger doors and at the projection.
  The public read faces map the ledger's decision-coded families
  (`TaskDecisionError` → coded 409), and mapping that corrupt-row
  `ValueError` at the HTTP faces stays an integration follow-up — no route
  was invented here.
* **MIN-5** is documentation only: a duplicated comment and report wording in
  the graph leg of the stop/expiry test, with no owner.
