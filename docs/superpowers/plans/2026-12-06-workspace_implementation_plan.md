# Workspace Filesystem Storage — Detailed Implementation Plan

> **Coordinator:** `@coordinator`  
> **Architecture Spec:** [workspace_filesystem_design.md](../specs/2026-12-06-workspace_filesystem_design.md)  
> **Confirmed Decisions:** A1 (Hybrid worker stdlib + OpenSandbox `/workspace`), A2 (`mode == "auto"` accepts `mutating_local` with plan; `mutating_external` still gates), A3 (Clean replacement of `workspace_*`, no backward compatibility for old workspace data/tool contracts), A4 (`api` mounts `WORKSPACE_ROOT` `:ro` in Phase 1).

---

## Execution & Verification Policy
- Every wave uses strictly disjoint `Write` sets across parallel `@implementer` slices, followed by landing/integration verification and `@reviewer` diff/test audit before starting the next wave.
- All API checks run from `apps/api/` via `uv run python scripts/run_selected_tests.py ...` on staged diffs (per `AGENTS.md`).
- Zero new Python/binary dependencies (`apps/api/pyproject.toml` and `apps/api/Dockerfile` stay unchanged).

---

## Wave Breakdown & Status Tracker

### Wave 1 — Config, Topology, POSIX Store & DB Schema
- [x] **1A. Config & Container Topology (`config-topology`)** *(Verified: `test_runtime_settings.py` 24 passed, `py_compile` + `bash -n` ok)*
  - `apps/api/src/openship/config.py`: Add `workspace_root`, `workspace_host_root`, `workspace_max_bytes`, `workspace_max_files`, `workspace_max_file_bytes`, `workspace_grep_max_files`, `workspace_grep_max_bytes`, `workspace_grep_timeout_seconds`.
  - `.env.example`, `.env.prod.example`: Document `OPENSHIP_WORKSPACE_HOST_ROOT`, `WORKSPACE_ROOT`, `WORKSPACE_HOST_ROOT`.
  - `docker-compose.yml`, `docker-compose.prod.yml`: Bind-mount `${OPENSHIP_WORKSPACE_HOST_ROOT:-./.openship/workspaces}:/var/lib/openship/workspaces:rw` in `worker` and `:ro` in `api`; pass `WORKSPACE_ROOT` + `WORKSPACE_HOST_ROOT`.
  - `deploy/sandbox/config.example.toml`, `scripts/init_sandbox.py`, `scripts/openship-stack`: Provision host workspace dir (UID `1000`-writable) and render non-empty `[storage] allowed_host_paths` into `config.local.toml` (fail closed if empty).
  - *Verify:* `cd apps/api && uv run pytest tests/test_runtime_settings.py` + `python3 -m py_compile` on touched scripts.
- [x] **1B. Zero-Dependency POSIX Workspace Store (`workspace-store`)** *(Verified: `test_workspace_store.py` 11 passed)*
  - New `apps/api/src/openship/workspace/store.py` (`ConversationWorkspaceStore`, `WorkspaceStoreError`):
    - Canonical UUIDv4 `conversation_id` validation; root directory `dir_fd` + `O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC`.
    - Strict relative path validator (reject `/`, `\`, NUL/control chars, `.` / `..`, >1024 bytes, symlink traversal at every component).
    - Regular-file enforcement (`O_NONBLOCK`, `stat.S_ISREG`, `st_nlink == 1` on open) rejecting FIFOs/sockets/devices/hardlinks.
    - Per-conversation write lock + atomic `O_CREAT | O_EXCL | O_NOFOLLOW` temp file + `os.replace()` + optional `expected_sha256`.
    - Methods: `ensure_conversation_dir`, `list_dir`, `read_file` (line-range, binary detection, `sha256`), `write_file`, `edit_file` (unique `old_text`/`new_text` or line-range edit + bounded unified diff + new `sha256`), `mkdir`, `glob`, `grep` (`fixed_string=True` default, ReDoS-guarded regex with short-timeout subprocess/cap, hard file/byte/match limits), `delete`, `move`, `usage`, `purge_conversation_dir`.
  - New `apps/api/tests/test_workspace_store.py`: Exhaustive boundary, symlink/FIFO/hardlink, TOCTOU, quota, binary, ReDoS/grep-cap, and purge tests.
  - *Verify:* `cd apps/api && uv run pytest tests/test_workspace_store.py`.
- [x] **1C. Workspace Lifecycle & Purge Integration (`workspace-lifecycle-purge`)** *(Verified: `test_workspace_maintenance.py` 22 passed)*
  - `apps/api/src/openship/workspace/maintenance.py`: Guard `purge_workspace` against active `WorkflowSandbox` / active runs and invoke `ConversationWorkspaceStore.purge_conversation_dir(conversation_id)` when purging a conversation workspace.
  - `apps/api/tests/artifacts/test_workspace_maintenance.py`: Add tests verifying filesystem workspace directory purge and active-sandbox/run purge guard.
  - *Verify:* `cd apps/api && uv run pytest tests/artifacts/test_workspace_maintenance.py`.

### Wave 2 — Capability Contracts, Tool Gateway & A2 Approval Routing
- [x] **2A. Capability & Gateway Support for `mutating_local` (`gateway-mutating-local`)** *(Verified: `test_contracts.py` + `test_gateway.py` 35 passed)*
  - `apps/api/src/openship/capabilities/contracts.py`: Extend `CapabilityManifest.effect` and `CapabilityManifestV2.effect` `Literal` with `"mutating_local"`; add `workspace_store` field to `ToolInvocationContext`.
  - `apps/api/src/openship/execution/gateway.py` & `apps/api/src/openship/runs/worker.py`: Dispatch `"mutating_local"` on local execution path alongside `"read_only_local"`; inject `ConversationWorkspaceStore` in `_tool_context`; verify `workspace_store` when `needs_workspace` is set; add workspace error codes to `_PRE_DISPATCH_MESSAGES`.
  - *Verify:* `cd apps/api && uv run pytest tests/execution/test_contracts.py tests/execution/test_gateway.py`.
- [x] **2B. A2 Approval Policy (`auto` vs `copilot`) (`a2-approval-routing`)** *(Verified: 88 passed in clean worktree; 1 test in `test_v6_native_plan.py` fails locally only when untracked `apps/api/.env` pins `TOOL_ENABLED_IDS` without `python_execute`)*
  - `apps/api/src/openship/runs/tasks/inference.py` (`TaskPlanV3` initial capability/risk tier seeding for `mode == "auto"` to allow `mutating_local`).
  - `apps/api/src/openship/runs/tasks/routing.py` (`_is_external_mutating_tier`, `_classify_v6_revision` parameterized by `mode` so `mutating_local` stays auto-approved in `auto` while `mutating_external` always gates).
  - `apps/api/src/openship/runs/nodes/planning.py` (`has_mutating_for_each` / `requires_gate` honors `mode == "auto"` for `mutating_local`, still gating `mutating_external` and `copilot` mode).
  - *Verify:* `cd apps/api && uv run pytest tests/test_task_routing.py tests/test_task_graph.py tests/test_v6_native_plan.py tests/test_v6_native_repair.py`.

### Wave 3 — New `workspace_*` Tools & A3 Clean Replacement
- [ ] **3A. New `workspace_*` Handlers & Capability Registration (`workspace-tools-registry`)**
  - `apps/api/src/openship/workspace/tools.py` & `schemas.py`: Implement bounded `workspace_list_dir`, `workspace_read_file`, `workspace_write_file`, `workspace_edit_file`, `workspace_mkdir`, `workspace_glob`, `workspace_grep`, `workspace_delete`, `workspace_move` (16 KiB payload ceiling, closed error vocabulary, archive guard).
  - `apps/api/src/openship/capabilities/catalog.py`, `definitions.py`, `policy.py`: Replace `workspace_list_files` / `workspace_read_file` manifests & definitions cleanly with the new filesystem `workspace_*` toolset.
  - *Verify:* `cd apps/api && uv run pytest tests/execution/test_definition_registry.py tests/test_capability_routes.py tests/test_tool_policy.py`.
- [ ] **3B. Remove Legacy `workspace_read_file` -> `ArtifactRef` Provenance Coupling (`a3-decouple-inputs`)**
  - `apps/api/src/openship/execution/publication.py`: Replace artifact-coupled `validate_workspace_result` with filesystem workspace tool result validation.
  - `apps/api/src/openship/runs/tasks/inputs.py`, `runs/nodes/execution.py`, `runs/task_graph.py`, `providers/errors.py`, `capabilities/definitions.py` (`python_execute`): Remove `bind_workspace_reads_for_step` / `requires_prior_read` artifact-read gating; authorize `python_execute` `input_ids` directly against owned `ready` `Artifact` rows; update planning prompt hints.
  - Update impacted tests & fixtures (`tests/test_workspace_task_input_flow.py`, `tests/test_task_input_*.py`, `tests/fixtures/planning_v2/*`).
  - *Verify:* `cd apps/api && uv run pytest tests/test_workspace_task_input_flow.py tests/test_task_input_bindings.py tests/test_v6_native_graph.py`.

### Wave 4 — OpenSandbox `/workspace` Mount Integration
- [ ] **4A. Pre-Implementation Smoke Check + Sandbox Mounts (`sandbox-workspace-mount`)**
  - Verify `POST /v1/sandboxes` `volumes` + `subPath` under `docker_runtime = "runsc"` & UID `1000:1000` (if local sandbox stack is running; otherwise verify client/session contract + unit tests and note runtime smoke check).
  - `apps/api/src/openship/sandboxes/contracts.py`: Include workspace mount flag/target in `RuntimeRequirements.key` so unmounted sandboxes are never reused.
  - `apps/api/src/openship/sandboxes/client.py` & `sessions.py`: Ensure `<conversation_id>/` exists via `ConversationWorkspaceStore` before create, pass single-conversation `/workspace` volume mount + `OPENSHIP_WORKSPACE_DIR=/workspace` in `POST /v1/sandboxes`, run pre-sandbox disk usage check.
  - `apps/api/src/openship/sandboxes/python_tool.py` & `tool.py`: Set default `cwd=/workspace` / expose `OPENSHIP_WORKSPACE_DIR=/workspace` while retaining `/outputs/<op>` for declared immutable artifact exports.
  - *Verify:* New/updated tests in `apps/api/tests/test_sandbox_diagnostics.py` / `test_v6_sandbox_profiles_io.py` + sandbox mount tests.

### Wave 5 — Read-Only API Routes & Frontend Explorer (A4)
- [ ] **5A. Read-Only Workspace HTTP Routes (`api-workspace-routes`)**
  - `apps/api/src/openship/workspace/routes.py` & `schemas.py`: Replace old artifact-proxy `/api/conversations/{id}/workspace*` routes with authenticated `:ro` filesystem tree/list, bounded file slice preview, and raw file download routes backed by `ConversationWorkspaceStore` (`dir_fd` + `O_NOFOLLOW`), keeping `/api/workspace` & `/api/workspace/conversations` intact.
  - *Verify:* API route + security traversal tests.
- [x] **5B. Web UI Explorer & Settings Toggles (`web-workspace-ui`)** *(Verified: `vue-tsc` ok, 46 files / 515 Vitest tests passed, `vite build` ok)*
  - `apps/web/src/types/index.ts`, `services/api.ts`, `stores/artifacts.ts` (or new workspace store), `components/chat/ConversationFiles.vue`, `views/ChatView.vue`: Browse workspace directory tree and preview/download workspace files alongside immutable artifacts.
  - `apps/web/src/components/settings/GlobalSettings.vue`: Group new `workspace_*` read/write toggles and remove stale `workspace_search_files`.
  - *Verify:* `cd apps/web && npm run type-check && npm run build` (or Vitest if configured).

### Wave 6 — Full Regression, Security Audit & Acceptance Gate
- [x] **6A. Verification, Lint & Reviewer Audit (`final-gate`)**
  - `@reviewer` signed off `[done] LGTM` after fixing gateway/publication workspace error maps, `planning.py` `mutating_external` gate, `tomllib` `allowed_host_paths` preflight + `WORKSPACE_HOST_ROOT` export, and test/lint fixes.
  - Frontend: `vue-tsc --noEmit` ok, `vitest run` 46 files / 515 tests passed, `vite build` ok.
  - API: `ruff check` clean on `src/openship` + touched tests; `py_compile` & `bash -n` ok; 30-module API gate 527 passed / 1 skipped (+ `test_contracts.py` updated & re-verified; 2 `python_execute` tests fail locally only when untracked `apps/api/.env` sets `TOOL_ENABLED_IDS` omitting `python_execute`, passing cleanly without `.env`).
  - Remaining out-of-scope/skipped checks: live OpenSandbox `runsc` + rootless Podman bind-mount smoke check and `--pg-lane` Postgres tests (not run without live Postgres/OpenSandbox daemon).


---

# Phase 2 Ledger — Artifact + Workspace Storage Merge

> **Status:** INTERRUPTED (weekly Gemini quota exhausted, resets 2026-12-12T23:37Z). Waves 1–3 implemented by workers; Wave 4 (tests) NOT done. All swarm workers cancelled. Progress below is as reported by workers on the board (`#42`–`#78`) and was **not independently re-validated** by the coordinator.
> **Location:** branch `task/workspace-filesystem-storage`. The Phase 2 worker drafts below were superseded; this work landed on the same branch through the review-remediation plan (`2026-12-11-workspace_filesystem_review_remediation_plan.md`), so the "uncommitted" status recorded here is historical, and commits `93e2ed6c` and `3ef9e778` are its ancestors.
> **Board:** swarm "Merge Artifact & Workspace Architecture", head `#78`. Manifest `#52` (architect), refined contracts `#53`.

## User-Approved Decisions (Phase 2)
1. **Merge physical storage, keep logical split.** Workspace = physical file operations. Artifact = DB metadata/registry of selected files only (not every agent-generated file is an Artifact).
2. **Unified root `WORKSPACE_ROOT`** (host: `WORKSPACE_HOST_ROOT`) containing:
   - `.storage-id` — single volume identity anchor
   - `workspaces/<conversation_id>/` — mutable working tree (agent / sandbox / synced uploads under `uploads/`)
   - `artifacts/projects/<project_id>/conversations/<conversation_id>/` — immutable registered blobs; **never mounted into OpenSandbox**; keeps existing `relative_storage_key` format (no DB key migration)
3. **`api` and `worker` both mount `WORKSPACE_HOST_ROOT` `:rw`** (user wants the API able to write, e.g. future code editing in UI). `artifacts/` and `workspaces/` stay separate directories.
4. **OpenSandbox** mounts only `<WORKSPACE_HOST_ROOT>/workspaces` + `subPath=<conversation_id>` at `/workspace`; `allowed_host_paths` allowlists only `workspaces/`.
5. **Upload sync (A1):** on upload, the API emits `artifact.created` (existing Event → Outbox → relay → `OS_EVENTS`). A background consumer in the worker copies the upload into `workspaces/<conv_id>/uploads/<safe_name>` as an **independent copy** (`st_nlink==1`, no hardlink/symlink).
6. **Workspace → Artifact registration (A2):** snapshot copy from `workspaces/` into `artifacts/` + new `Artifact` row; exposed as service, API route, agent tool `workspace_register_artifact`, and UI action.
7. **Quotas (A3):** keep separate `ArtifactQuota` (DB) and workspace filesystem caps. **Clean start** — drop `artifactdata`, no migration helper.
8. Earlier in this session: `OPENSHIP_WORKSPACE_HOST_ROOT` removed; Compose uses `WORKSPACE_HOST_ROOT` directly (commit `3ef9e778`).

## Wave Status

### Wave 1 — Storage core + infra  ✅ implemented (reported)
- [x] **1A storage core** — `workspace/posix.py` (new, shared POSIX primitives), `workspace/store.py` (uses posix.py; `subdir="workspaces"` default; `require_storage_id`; `copy_verified_file()`), `artifacts/filesystem.py` (`LocalArtifactStore(root, storage_id, *, anchor_root=None)`; unified mode: `.storage-id` in `anchor_root`, `initialize()` creates `workspaces/` + `artifacts/`; `anchor_root=None` preserves legacy behaviour), `config.py` (`artifact_root: Path | None = None` kept only as optional test override; unified default is `<workspace_root>/artifacts`).
- [x] **1B-infra** — `docker-compose.yml`, `docker-compose.prod.yml`, `.env.example`, `.env.prod.example`, `apps/api/.env.example`: removed `ARTIFACT_ROOT` + `artifactdata` volume; `api` mount changed `:ro` → `:rw`.
- [x] **1B-sandbox** — `deploy/sandbox/config.example.toml`, `scripts/init_sandbox.py` (creates `workspaces/` + `artifacts/`, renders `allowed_host_paths` = `<root>/workspaces`), `scripts/init_messaging.py` (worker may pull `OS_EVENTS.workspace-sync-v1`), `scripts/openship-stack`, `sandboxes/client.py` (`host.path = <host_root>/workspaces`).

### Wave 2 — Maintenance, NATS topology, registration  ✅ implemented (reported)
- [x] **2A** — `artifacts/maintenance.py` (`configured_store()` unified, falls back to `settings.artifact_root` override), `workspace/service.py`, `workspace/maintenance.py` (purge wipes `workspaces/<conv>` and preserves `_session_lineage_artifact()` blobs; `verify_restored` covers unified storage), `runs/tasks/inputs.py` + `verification.py` now call `configured_store()`.
- [x] **2B** — `messaging/topology.py`: new `WORKSPACE_SYNC_CONSUMER = ("OS_EVENTS", "workspace-sync-v1")` added to `REQUIRED_CONSUMERS` only (`EXECUTION_CONSUMERS` intentionally unchanged so `gates.py`/`cli.py`/`capacity_recovery.py` stay intact); `artifacts/routes.py` `configured_store()` unified.
- [x] **2C** — `workspace/registration.py` (new, `register_workspace_file_as_artifact()`, `WorkspaceRegistrationError`), `workspace/schemas.py`, `workspace/routes.py` → `POST /api/conversations/{id}/workspace/files/register` (201).

### Wave 3 — Consumer, tool, UI  ✅ implemented (reported)
- [x] **3A** — `messaging/workspace_sync_consumer.py` (new, `WorkspaceSyncConsumer`; handles `artifact.created` for `kind="upload"`, `status="ready"`; idempotent same-sha skip; collision → `<stem>-<id[:8]><ext>`; emits `workspace.file_synced`; transient error → nak, permanent → ack), `messaging/worker.py` (runs it concurrently with `RunConsumer`).
- [x] **3B** — tool `workspace_register_artifact` (10th `workspace_*` tool, `mutating_local`): `workspace/tools.py` (registration import is lazy to avoid a circular import: `events/service` → `execution/reads` → `capabilities/definitions` → `workspace/tools` → `artifacts/routes` → `events/service`), `capabilities/catalog.py`, `capabilities/definitions.py`, `execution/gateway.py`, `execution/publication.py`, `GlobalSettings.vue`.
- [x] **3C** — web: `types/index.ts`, `services/api.ts` (`workspaceApi.registerArtifact`), `stores/artifacts.ts` (`registerWorkspaceFile`), `ConversationFiles.vue` (pills `All`/`Workspace`/`Artifacts`, synced + artifact badges, `register-workspace-file-button`), `ChatView.vue`.

### Wave 4 — Tests  ⏳ NOT DONE (interrupted by quota; workers `w8-*` never produced a report)
Worker briefs are on the board: `#75` pkg, `#76` storage, `#77` features, `#78` web. Last observed working-tree state: only the four web test files below show as modified (completeness unknown); **no API test file is modified and the two new API test files do not exist**.
- [ ] **4-pkg** (`#75`) — update outdated assertions: `tests/test_opensandbox_packaging.py` (`allowed_host_paths` ends with `/workspaces`; no `artifactdata`/`ARTIFACT_ROOT`), `tests/test_phase4_packaging.py` (L34–38 still assert `artifactdata` + `ARTIFACT_ROOT`; replace with `WORKSPACE_HOST_ROOT:…:rw` on api+worker and `WORKSPACE_ROOT`), `tests/test_messaging_packaging.py` (L204 `artifactdata` assertion; worker ACL), `tests/test_messaging_topology.py` (~L103–107) and `tests/test_messaging_cli.py` (`_report()` lists 3 consumers; add `("OS_EVENTS","workspace-sync-v1")`), `tests/test_sandbox_workspace_mount.py` (`test_client_create_attaches_workspace_volume_when_configured` asserts old flat `host.path`).
- [ ] **4-storage** (`#76`) — `tests/test_workspace_store.py` (add coverage: `subdir`, `require_storage_id`, `copy_verified_file`, unified `anchor_root`); fix 3 tests that still assert flat `store.root/<conv_id>` instead of `store.root/workspaces/<conv_id>`: `test_purge_workspace_deletes_conversation_workspace_dir_via_settings`, `test_workspace_tree_file_and_download_routes`, `test_workspace_ro_routes_refuse_traversal_and_symlinks` (`tests/artifacts/test_workspace_maintenance.py`, `tests/test_conversation_workspace.py`); update expected workspace tool sets for `workspace_register_artifact` in `tests/execution/test_contracts.py` (L48–69, L94–105), `test_definition_registry.py` (L279–290), `test_gateway.py` (L402–415).
- [ ] **4-features** (`#77`) — NEW `tests/test_workspace_sync_consumer.py` (independent copy/`st_nlink==1`, idempotency, collision, skip non-upload/archived, ack/nak, `run_worker` dual consumers) and NEW `tests/test_workspace_register_artifact.py` (service, route 201/404/415/422, replay/409, tool).
- [ ] **4-web** (`#78`) — `apps/web/tests/{GlobalSettings,ConversationFiles,ConversationFilesStore,ChatView}.test.ts` (modified in worktree; completion unknown). `GlobalSettings.test.ts` ~L212 needs `workspace_register_artifact`.
- [ ] **Many other tests still reference `settings.artifact_root` / `LocalArtifactStore(tmp, id)` directly** (grep `artifact_root` under `apps/api/tests`, incl. `integration/`, `full_stack/`, `fixtures/planning_v2/native_journey.py`). These should keep working because `artifact_root` remains an optional override, but they have not been re-run against the unified store. Full-stack/integration helpers that export `ARTIFACT_ROOT` env should be switched to `WORKSPACE_ROOT` eventually.

### Wave 5 — Docs, review, gates  ⏳ NOT STARTED
- [ ] Docs still describing the old layout: `docs/operations/artifact-storage.md` (backup of `artifactdata` volume), `docs/operations/messaging.md`, `docs/operations/container-users.md`, `docs/development.md` (L234), `docs/testing/phase4-acceptance.md`, `apps/api/README.md` (`ARTIFACT_ROOT` row). Document: unified root layout, `init-artifacts` now also initializes `workspaces/`, clean-start (no `artifactdata` migration), `api` is `:rw`.
- [ ] `@reviewer` audit of the Phase 2 diff against contracts in `#53` (key risks: sandbox can never reach `artifacts/`; sync copies are independent; purge preserves session-lineage artifacts; `api` `:rw` writes must keep `assert_active_conversation`, filename sanitisation, quota guards).
- [ ] Final gates: `bash -n scripts/openship-stack`; `cd apps/api && uv run ruff check src tests`; staged `uv run python scripts/run_selected_tests.py`; pre-push `--full-lane` (+ `--pg-lane` if Postgres env set); `cd apps/web && npm run typecheck && npm run test:run && npm run build`.
- [ ] Commit Phase 2 on `task/workspace-filesystem-storage` using the git-workflow skill (file-based message + `rayloc scan`; never `--no-verify`). No push / PR requested yet.

## Known Caveats / Notes For The Next Agent
- Worker model quota: `Gemini 4 Hydrogen (High)` exhausted until 2026-12-12T23:37Z. User switched the coordinator model to Claude Sonnet 5.5 (High); Claude models showed 100% quota. Re-resolve roles with `swarm{action:"models", all:true}`. Worker names must be ≤ 24 chars.
- Sandbox-restricted runs cannot execute `tests/test_opensandbox_packaging.py::test_standard_smoke_requires_python_312_node_and_sympy` (needs network for `uv pip sync`); it passes when run with network access.
- `.git` is read-only in the default sandbox: `git add/commit/reset` need the unsandboxed path (one command at a time).
- Pre-commit runs `--full-lane` with 8 shards when shared fixtures are staged; transient 30 s `alembic upgrade head` timeouts under CPU contention have occurred and passed on re-run.
- Local untracked `apps/api/.env` that pins `TOOL_ENABLED_IDS` without `python_execute` breaks 2 `python_execute` tests on `main`; not a code bug.
- Do **not** run `git clean` in the main checkout (would delete untracked `.env`, `apps/api/.env`, `secrets/`).
- Pre-existing unrelated unstaged item seen earlier in the worktree: untracked `docs/reviews/2026-12-08-server-agents-workspace-storage-survey.md` (not part of this work).
- Open design notes (not decided, low priority): UI sync badge relies on `workspace.file_synced` events — confirm the web client actually receives/handles that event type; `workspace_register_artifact` uses `request_key = f"{operation_id}:ws-tool"` to satisfy `reserve_artifact`'s `<uuid>[:alias]` format.

## Resume Checklist
1. `swarm{action:"models", all:true}` → resolve models per `se-swarm` skill; revive or spawn workers (do not fork).
2. Re-dispatch Wave 4 slices from board briefs `#75`–`#78` (they are self-contained) — verify each worker's `Write` set stays disjoint.
3. Run Wave 5 (docs → reviewer → final gates → commit).
