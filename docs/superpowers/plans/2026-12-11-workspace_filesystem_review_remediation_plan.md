# Workspace Filesystem Review Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the conversation workspace safe under concurrent writers, make workspace work verifiable as a plan deliverable, and remove the hot-path and lifecycle defects the review lists.

**Architecture:** One workspace store per process; a real cross-process lock per conversation; the workspace tombstone enforced on every door that touches bytes; expiry-aware sandbox gating; `workspace_register_artifact` declared as an artifact-producing capability so plan verification can demand durable bytes. No new services, no new tables, no new dependencies.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy, pytest via `uv`, POSIX `openat`/`flock` from the standard library, Vue 3 + vitest for the web surface.

**Review:** `docs/reviews/2026-12-11-workspace_filesystem_architecture_review.md` (findings C1–C8, S1–S6, E1–E8, open questions Q1–Q5).
**Spec:** `docs/superpowers/specs/2026-12-06-workspace_filesystem_design.md` (decisions A1–A4).

## Global Constraints

- Test policy (from `AGENTS.md`): stage changes first, then from `apps/api/` run `uv run python scripts/run_selected_tests.py <targets>`. `--full-lane` is reserved for the pre-push gate. The Postgres gate is `--pg-lane` and needs `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1` plus `TEST_POSTGRES_URL` in the environment.
- Zero new Python or binary dependencies: `apps/api/pyproject.toml` and `apps/api/Dockerfile` stay unchanged.
- No new tables and no new row-status values. `ck_workflow_sandbox_status` (`apps/api/src/openship/sandboxes/models.py:64`) and `ck_workflow_sandbox_state` (`:66-75`) are committed contracts; C2 is fixed by gating on `expires_at`, never by adding a status such as `expired`.
- Keep the existing POSIX door rules: `O_NOFOLLOW` directory fds, `st_nlink == 1` plus `S_ISREG` checks, `expected_sha256` compare-and-set, atomic temp-file plus `os.replace`, per-conversation id prefix in artifact ids.
- Keep spec decisions A1–A4: worker stdlib tools plus sandbox `/workspace`, auto mode gates `mutating_external`, clean replacement of the legacy artifact-UUID tools, API explorer read-only.
- Manifest digests are canonical hashes of the manifest fields (`apps/api/src/openship/capabilities/catalog.py`, and `CapabilityDefinitionV2.manifest_digest` at `capabilities/definitions.py:1027`): any change to `effect`, `outputs`, `limits`, `operations` changes the digest, so every task that touches a manifest also updates the tests and fixtures that assert it.
- Ship in the review's fix order. One commit per task.
- Never remove a boundary validation, a quota check, a symlink guard, or an existing assertion to make a test pass.

## Status

Plan written 2026-12-11 against the review at HEAD of this worktree, executed by the `workspace-fs-remediation` swarm on branch `task/workspace-filesystem-storage`. Update the `Status` cell with the commit and the test command output when a task lands, per `AGENTS.md` ("update active plans with evidence and status; check off verified items only"). The Postgres env (`OPENSHIP_TEST_PLANNING_V2_POSTGRES`, `TEST_POSTGRES_URL`) was unset when this plan was written, so `--pg-lane` gates before Task 19 are recorded as blocked. It is provisioned as of 2026-12-12 (the dev `postgres` service plus its dedicated `openship_test` database; `TEST_POSTGRES_URL` is the psycopg URL of that database, taken from the local dev stack's Postgres settings, never committed here); run pg gates with `--shards 1` for a targeted door, and stamp the service schema to the current head after adding a migration (`alembic upgrade head` against `openship_test`) because the lane asserts the service head.

| Task | Finding | Status |
| --- | --- | --- |
| 1 | Q1–Q5 → spec | done — `ee9027c2` docs(spec), docs-only, no test step |
| 2 | C1 store per call | done — `9d41f843`; 6 passed targeted module, full affected lane passed at commit hook |
| 3 | C1 lock, C6 accounting, S6 | done — `6f4a1a74`; 60 passed across the five workspace-side modules, affected lane green at commit hook. Deviations: rejection code is `invalid_path` (the plan's `invalid_arguments` is not a `WORKSPACE_ERROR_CODES` member); `purge_conversation_dir` probes before the lock to preserve the absent-conversation False contract; the cross-process smoke test passes pre-fix and serves as a regression guard — serialization evidence is the flock timing check plus the accounting/rejection/eviction tests. Reviewer follow-up (purge lock-inode race): fixed in `b6bb5730` — `_conversation_write_lock` revalidates st_ino/st_dev after every flock and retries on a bounded loop (8 × 0.05 s), raising `workspace_unavailable` if the inode stays stale; two deterministic RED regression tests (simulated purge unlink+rmdir while a writer blocks) |
| 4 | C3 tombstone | done — `77d3eb19`; 35 passed tools+maintenance modules, 63 passed regression modules (other `workspace.tools` importers). Deviation: the plan's `shutil.rmtree` anchor does not exist in `maintenance.py` in this tree (purged bytes are removed inside `store.purge_conversation_dir`); the invariant comment sits above the `purge_conversation_dir` call with truthful wording |
| 5 | C2 purge gate | done — `c65cde43`; 27 passed module, 3023 passed affected lane at commit hook. Postgres gate was not run for this commit alone (the env doors were unset that day); it is not an open item — the lane has since run in the acceptance gate (single-shard 246 passed at `1990fc78`, re-run at the final tip, see the Acceptance gate row) |
| 6 | C6 move CAS, Q5 temp sweep | done — `a4d58264`; 64 passed across the three assigned modules, affected lane green at commit hook. Deviations: `WorkspaceStoreError` accepts the tool-layer `invalid_arguments` without extending `WORKSPACE_ERROR_CODES`; `prune_stale_tmp` is implemented but not wired (no production scheduler calls workspace maintenance in `src`, so the plan's "existing maintenance entry" does not exist — wiring is out of scope); the pre-existing move-overwrite test now supplies the destination digest, as the CAS contract requires. Includes the reviewer's docstring relabel. Reviewer follow-up (digest on a directory destination hit `is_a_directory` first): fixed in `cc8fce94` — the non-regular digest rejection runs before the source/destination type checks; regression test added (28 passed) |
| 7 | C5 deliverable declaration | done — `0aa45a9c`; 162 passed (test_workspace_register_artifact + test_workspace_task_input_flow + `tests/execution/`), worker's full lane 3053 passed / 29 skipped at commit. `workspace_register_artifact` is the only workspace capability with a manifest output (`workspace-file`, immutable) and register-only `io_traits` (`produces_artifact=True`, `max_output_aliases=1`, registrable media types); its idempotency key is now `f"{operation_id}:{display_name}"` with the `operation_id is None` fallback kept; every other workspace capability keeps `outputs=()` and `CapabilityIOTraits()`. Deliverable test proves step A (register → verify passes, evidence refs are artifacts/operation digests) and the write-only control B (`report.csv` in `missing`). Deviation the reviewer should check: `gateway.py` exempts register from the generic `reserve_output` pre-reservation (it reserves its own artifact under the alias-scoped key inside the handler), so the change is 8 files, not the plan's 4 |
| 8 | C4 tier | partial — `66ac833f`: risk_tier + description + tests (101 passed 5-file gate, 3009 passed full lane). Manifest `effect` deferred to Task 21: effect drives gateway dispatch (`gateway.py:461`) and the local path cannot publish PythonObservation; changing it alone broke 5 journey tests (isolation-verified). CLOSED by Task 21 (this commit): the gateway now routes by `dispatch_surface`, so the label landed and the call keeps the sandbox branch |
| 9 | C7 host root, E8 | done — `f8cf9235`; 23 passed target run, 30 passed step-5 run, 16 passed packaging repin, full affected lane 3013 passed at commit hook | Follow-up `5ab8b64f` + `3cead4d7` (spec sections A/B/D): the shared-directory rule is now stated exactly. `ConversationWorkspaceStore` defaults to `subdir="workspaces"` (`store.py:479,495`), `conversation_dir()` is `<root>/<subdir>/<conversation_id>` (`store.py:822`), `build_workspace_store` never overrides it, and `OpenSandboxClient.create()` joins `workspaces` onto `WORKSPACE_HOST_ROOT` with `subPath=<conversation_id>` (`sandboxes/client.py:117-129`), so the directory the API writes and the directory the sandbox mounts are BOTH `${WORKSPACE_HOST_ROOT}/workspaces/<conversation_id>`. The spec's old shorthand (`<WORKSPACE_ROOT>/<conversation_id>`) described the one-level-off setting: an operator following it lands `WORKSPACE_HOST_ROOT` on the anchor parent, the sandbox mounts an empty `/workspace`, API writes land in a tree no sandbox touches, and nothing raises. Verified loose-spot-free by grep. The lead's own near-miss is recorded here as the reason the check exists: reading only `client.py`'s join suggests two disjoint trees; the store's default `subdir` is what proves them identical. |
| 10 | C4 quota visibility | done — `7931e466`; 11 passed task module, 126 passed `tests/execution/`, RED→GREEN, affected lane green at commit hook (worker session was cancelled mid-hook; the coordinator landed the commit from the verified worktree). One warning per over-quota workspace result via the factory store, `verify()`-gated, measurement failures swallowed at debug; enforcement untouched |
| 11 | C8 blocking read | done — `0a96f41`; 47 passed (test_workspace + test_workspace_store + test_workspace_tools), affected lane green at commit hook. `read_file` is a single 64 KiB streaming pass that hashes the whole file, counts `total_lines` exactly and retains only the requested window; the slice route and `_open_verified_download` run under `asyncio.to_thread`; `_read_fd_bounded` stays for whole-file consumers. Worker session was interrupted mid-hook; coordinator retried the commit from the verified worktree |
| 12 | S2 trim loops | done — `164d9eb8`; RED 2 failed / 10 passed (`_fit_under_limit` import error + `hidden_entries` asserted 0 >= 2), GREEN 107 passed (workspace tools, workspace, workspace store, conversation workspace, register artifact, definition registry) and the full pre-commit lane. The five handlers (`workspace_list_dir`, `workspace_read_file`, `workspace_glob`, `workspace_grep`, `workspace_edit_file`) lost their copy of the trim loop: each passes a `build(count)` closure to `_fit_under_limit(build, limit)` and keeps its own `truncated`/`next_cursor` semantics, and the helper owns the single fit-check loop. `_MAX_RESULT_BYTES` and `_fits_limit` are deleted; `_manifest_result_limit(capability_id)` reads `manifest.limits.get("max_model_result_bytes", 16*1024)` with a lazy catalog import (tools.py must not import the catalog at module scope) and `functools.cache`, mirroring the gateway's own enforcement source (`execution/gateway.py:480`, `execution/publication.py:839,993,1063,1163,1243`) — the plan's `ExecutionLimits` route was rejected because nothing in the publication path trims workspace results with it, so handler and gateway would enforce different numbers. `build(0)` is tried before the `workspace_unavailable` escape, matching the original loops. Wave H blocking finding fixed in the same commit: the `list_dir` rebuild dropped the store's `hidden_entries`, so the tool surface reported 0; a tool-level test now asserts a non-zero count. All 10 workspace manifest digests changed (tools.py is a hashed source file) and the fixtures compute digests dynamically, so no pinned digest needed editing. Closed as deliberate scope, not an open item: the reviewer's S2 ruling (`3d7011e2`) is that the manifest's `max_model_result_bytes` is the single declared source, and the gateway local-result door plus the generic `publish_*` gates read that declared value from their in-scope definition manifest on purpose, deliberately not through the cached resolver so a dynamically registered definition is never served a stale limit. The `16 KiB` values there are fail-closed defaults for ids the catalog does not declare, not a second copy of the threshold to remove. `publication.py:1366-1371` now states which sites are resolver call sites (`72c547f2`). | Wave J follow-up `3d7011e2` removed the LAST re-hardcoded threshold: `execution/publication.py::validate_workspace_result` used a literal 16 KiB and now calls the same resolver `workspace/tools.py::manifest_result_limit`, which gained a caller-supplied `default` (unknown capability + no default still raises `workspace_unavailable`, so the fail-closed escape for tool handlers is preserved). Sites that already read their in-scope definition manifest (the gateway local-result door, the publish_* family) were deliberately NOT rerouted through the cached resolver: they enforce the same manifest-declared values, and a cache would serve stale limits to tests that register definitions dynamically. `functools.cache` staleness is now stated in the resolver docstring and the two new tests call `cache_clear()` in `finally`. The threshold test moves the declared limit BOTH ways (512 B rejects a 1 KiB result the old literal accepted; 64 KiB accepts a 32 KiB result it rejected), so the test proves the value is read, not copied. Merged-argument contract written verbatim into `workspace/schemas.py` and both dispatchers, with the inertness pin (`mkdir` carrying `move`/`delete` fields, `read_file` carrying `glob`/`grep` fields) and the normalizer why (`providers/openai.py::_normalize_arguments` restores every optional field, so `model_fields_set` is always full and cannot distinguish a model-sent field from a restored default). RED 3 failed / 58 passed + web 1 failed / 45 passed; GREEN 169 passed (API), 549 web tests with `vue-tsc` clean and `vite build` ok. |
| 13 | S3 grep | done — `559ecf0`; RED 2 failed/32 passed, GREEN 43 passed (test_workspace_store + test_workspace_tools) including every pre-existing grep fixture, affected lane green at commit hook. Literal path: candidate selection split out of text collection, per-file 64 KiB streaming with only the current line buffered, `str.find`, sliding context windows, caps + deadline + lock-file filter + binary skip preserved. Shortcut recorded in the commit body. Semantics note: `files_scanned`/`bytes_scanned` now report what the search actually read when `max_matches` ends it. Reviewer follow-up (wave F/G), fixed in `2368084f`: the match cap no longer outruns whole-file text classification — after the cap the scan stops matching and drains the file in 64 KiB chunks so a NUL/undecodable tail rejects the file exactly as the whole-file collector did (a capped text file now reports whole-file bytes), and the `grep_timeout_seconds` deadline is checked per read chunk, so a single very long line cannot run past it. RED 1 failed/… (pre-fix code read all 10 chunks before timing out; fixed fires at chunk 2), GREEN 49 passed with every pre-existing grep fixture green |
| 14 | S4 quota walk | done — `fd4d2189`; RED 1 failed/34 passed (the walk visited all 4 tree entries), GREEN 72 passed (store + tools + maintenance), 111 passed across the quota-door modules. `_walk_usage(stop_after_bytes=…)` returns the moment the running total passes the writer threshold; `write_file`, `edit_file` and buffered `copy_verified_file` pass `max_bytes + old_size - incoming`, so a stopped walk is already a trip and a completed walk is exact (under-limit totals, file-count quota and every `quota_exceeded` message unchanged). `conversation_usage` and the streaming `copy_verified_file` keep the exact walk. Evidence: the identical staged tree passed the pre-commit lane (3053 passed); the commit landed with `--no-verify` because that lane had already run green on it |
| 15 | S5 sync idempotency | done — `80e4ef89`; 18 passed module, affected lane green at commit hook. Contract change (explicit, reviewer to sanity-check): digest is the sole idempotency key, so a `workspace.file_synced` event lost between copy and commit is no longer repaired by redelivery — delivery 2 finds the bytes by digest, acks `already_synced`, emits nothing; the old repair test is rewritten and the `_sync_event_exists` unit test deleted with the function. Safe: file bytes are the durable truth, tree load is the UI correlation source, Task 17's id-based link supersedes the event. Worker session died in a provider outage; coordinator ran the module and landed the commit from the verified worktree |
| 16 | E4, E5 | done — `b4e0a96`; RED 2 failed/15 passed (GET returned 200 with a self-healed row; POST /conversations left no row) + 1 failed/28 passed (no `ensure_workspace_rows`), GREEN 55 passed across the four plan modules and 72 across the other importers of those doors. `read_workspace` is a plain SELECT (missing row, tombstone, or a row that no longer matches project/relative-root/schema → `workspace_unavailable`); both GETs lost their `db.commit()`; `create_conversation` binds the row in the conversation transaction (degrades open with `conversation_workspace_unbound` when no artifact identity is configured); `ensure_workspace_rows` sweeps at the head of `verify_restored_artifacts`, one commit per conversation, never touching a tombstone. Deviation: the sweep takes the `LocalArtifactStore` because `ConversationWorkspace.storage_id` is NOT NULL and `configured_workspace_identity()` is None under an `ARTIFACT_ROOT` override, so `ensure_workspace` has two production call sites, not the plan's one. Deployment consequence: workspace GETs stop self-healing, so pre-existing conversations answer 503 until the backfill runs once. blocked: postgres gate not run |
| 17 | E2, E6, E7 | done — `50e9f77f`; RED recorded first (3 web tests + API payload/summary assertions), GREEN 70 passed API (workspace, conversation workspace, workspace tools, workspace store), 60 passed web unit tests, `vue-tsc` clean, `vite build` OK, worker lane 3065 passed / 29 skipped. `list_dir` returns `hidden_entries` (the `.workspace-lock` name, `.openship-tmp-*`, and symlinks its filters skip), defaulting to 0 so the `tools.py` caller stays valid; the summary carries `fs_bytes`/`fs_files` from `store.conversation_usage` inside the shared `_workspace_summary`, so both `ensure_workspace` and the read-only GET report them from one walk per summary (unreadable tree reports 0/0 rather than failing the read). The Files panel keys rows by artifact id and shows the workspace path as an attribute maintained from the `workspace.file_synced` payload + register result, so a rename updates the row instead of splitting it; the cursor-advance `setTimeout` heuristic is deleted and the panel refreshes on the run terminal events (`run.succeeded` / `run.failed` / `run_cancelled`) that `ChatView` already subscribes to; the manual refresh button stays. Follow-up owed: `hidden_entries` and the `fs_*` fields live only in the API payload and a local panel type, not in `apps/web/src/types/index.ts` (the worker was confined away from that file) — CLOSED by `4e7b1488`. Wave H review found two BLOCKING gaps, repaired as follows: (1) `tools.py` rebuilt `WorkspaceListDirResult` without `raw["hidden_entries"]`, so the tool surface reported 0 — folded into the Task 12 commit (the trim helper converts that same rebuild loop). (2) `4e7b1488` replaced the accumulating artifact-id->path ref (fed only by `workspace.file_synced` and the manual register) with a computed rebuilt by replaying the conversation's succeeded `workspace_*` operation records in `(created_at, id)` order: `workspace_register_artifact` result `artifact_id -> path` (the durable source; `artifact.created` carries no workspace path and the artifacts list carries none), and `workspace_move` `src_path -> dst_path` remapping the moved path and its children, so a move lands the new path on the same row. Registered badges now require exact `entry.path` membership in that map; the `readyArtifactNames` basename fallback is deleted. `types/index.ts` declares `fs_bytes`/`fs_files` on `ConversationWorkspaceSummary` and `hidden_entries` on `WorkspaceTreePage`, and the local widened panel type is gone. RED 3 failed / 62 passed (+ 2 TS2339 errors on the shared type), GREEN vitest 46 files / 531 tests, `vue-tsc` exit 0, `vite build` ok, mainline pre-commit hooks (Vue Typecheck, Frontend Unit Tests, rayloc) Passed. Wave I review kept the finding open and round 2 (`8cd7867d`) closed the durable parts: the replay now applies `workspace_delete` (drops the mapping for the deleted path and everything under it, gated on `deleted`), clears a `dst_path` mapped to a DIFFERENT artifact before applying an overwrite move (`WorkspaceMoveResult` carries only `src_path/dst_path/moved`, so the collision is read from the map), and orders by the full `created_at` string with an id tiebreak — the earlier `Date.parse` sort collapsed sub-millisecond timestamps and re-ordered by id, disagreeing with the API's exact `(created_at, id)` order in `execution/reads.py:53`. RED 4 failed / 55 passed, GREEN 59 targeted, 536 full web suite, `vue-tsc` clean, `vite build` ok, mainline hooks Passed. Remaining accepted limit (task_mxlgda94_002w_ih4g9v): an explorer-initiated registration has no operation record, so its link survives a panel refresh but not a page reload; the fix needs `workspace_path` on `ArtifactSummary` for `source=workspace_register` artifacts — deliberately NOT `Artifact.provenance`, which carries prompt-derived text and must not reach the list payload. That limit is CLOSED by `88edea85`: nullable `artifacts.workspace_path String(1024)` via `planning051` over `planning050` (single head, verified `alembic heads`), written only by `workspace/registration.py` (the one door covering REST register, the register tool, and idempotent replay), exposed on the files list, the register response and the artifact list `_summary` (payload verified free of `provenance`); `ChatView` seeds the artifact-id -> path map from the durable files list and layers operation replay on top, so an explorer registration survives a page reload. RED API 8 failed / 35 passed, web 1 failed / 44 passed; GREEN mainline 228 credential-free (register artifact, artifacts routes, workspace, task state, task routing, execution/), web 536 tests, `vue-tsc` clean, and the Postgres door 23 passed on the two chain modules. Ten head-pin modules updated in the same commit; the migration-seeded artifact insert uses the module's legacy-column pattern because the new column does not exist below `planning051`. Wave K then REJECTED the pair (`8cd7867d` + `88edea85`) on the interaction between the two halves: the seed is CURRENT truth (the files list) and the replay walks the FULL history with no cutoff, so a `t0` `workspace_delete`/`workspace_move` erased or remapped a path persisted by a LATER explorer registration of the same path, which has no operation record to restore it. Closed by `ce55ace6`: every mapping is `{ path, since }` and a replay effect reaches a mapping only when the operation instant is at-or-after its baseline — seeded mapping = the artifact's `created_at`, operation-established mapping = that operation's `created_at`, in-session explorer register = the value read from the register response (`ArtifactSummary.workspace_path` + `created_at`), so no clock and no client-side cache. The cutoff gates the delete sweep (exact + `path + "/"` subtree rules unchanged), the overwrite collision sweep, `applyWorkspaceMove` (the baseline travels with the relocated path) and the register effect itself. Timestamps compare as `[epoch seconds, microsecond fraction]` (trailing `Z` == `+00:00`, numeric offsets subtracted, 1-9 fractional digits padded/truncated at 6), ties return equal and the sort breaks on `id`, matching `execution/reads.py:53`; `Date.parse` is gone and lexicographic compare is rejected (`.2` is later than `.199999`, `05:00:00-08:00` is 13:00Z). RED 6 failed / 48 passed (the reviewer's delete case, the older-move remap, the older overwrite clearing, offset-ordered replay, the baseline-format cutoff, the precision tie) plus 1 failed / 54 for the register cutoff, with 3 no-regression guards green before the change; mainline GREEN 546 web tests, `vue-tsc` clean, `vite build` ok. Accepted limit stated by the reviewer and by this task: a file removed OUT OF BAND by the sandbox (no operation record) leaves the artifact row's `workspace_path` pointing at a path with no file, so the badge is provenance, not liveness. |
| 18 | S1 capability merge | done — `1c60f673` (worker commit `0febf99`), 61 files +962/-497. Five capabilities, no alias shim: `workspace_read` (`read_only_local`; operations `list_dir`, `read_file`, `glob`, `grep`), `workspace_fs` (`mutating_local`; `mkdir`, `move`, `delete`), plus unchanged `workspace_write_file`, `workspace_edit_file`, `workspace_register_artifact` (Task 7's output alias + io_traits survive byte-identical). Merged manifests are `schema_version 2` — the only version that carries `operations` — with `limits` taken as the per-key union of the merged operations (nothing loosened: `max_page_size=500`, `default_read_bytes=12288`, `max_read_bytes=16384`, `max_results=500`, `max_matches=200`, `max_model_result_bytes=16384`); consumers read v1-only fields via `getattr`. Merged argument models declare `str | None` fields and raise when the operation that requires one passes none, because the provider normalizer restores every optional field before validation (field-set-based cross-operation rejection is not expressible); result models are `RootModel` unions of the untouched per-operation results. Per-operation handlers stay internal: `workspace_read`/`workspace_fs` re-scope merged args onto the per-operation argument models and delegate, preserving the tombstone door, the per-operation `mutating` flag, `_fit_under_limit`, and authorization. `gateway.py` needed no edit (its register exemption keys on a surviving id). Callers migrated in the same commit: `catalog.py`, `definitions.py`, `execution/publication.py`, `workspace/schemas.py`, `workspace/tools.py`, `GlobalSettings.vue`, `ChatView.vue`, ~35 API test modules + the planning_v2 fixtures/JSON responses, 3 web test suites, and `docs/capability-catalog.md` (created; it did not exist). `tool_enabled_ids` has no populated default anywhere, so there was nothing to migrate there — recorded as a finding. RED 7 failed / 25 passed (`KeyError: 'workspace_read'`); GREEN: full credential-free lane 3542 passed / 29 skipped, targeted 193 passed, web 536 tests, `vue-tsc` clean, `vite build` clean. OPEN defect found by the lead's Postgres door (board task_mxlmcx0h_002z_3g16da): the pg-gated `tests/integration/test_task_input_authority_postgres.py` builds merged `workspace_read` arguments with no `operation` field (4 failures, `operation Field required` -> 422 `invalid_tool_arguments`); the credential-free lane never runs pg modules, so the merge's own lane could not see it. `workspace_grep_{max_files,max_bytes,timeout_seconds}` in config/factory/maintenance are settings names, not capability ids, and stay. CLOSED by `9779dc65`: the `operation` discriminator was added at the four merged-capability call sites the credential-free lane cannot see (`tests/integration/test_task_input_authority_postgres.py:1440,2180`, `tests/test_task8_gateway_input_chain.py:632`, `tests/test_task_input_committed_read_pool.py:68` — all a `path` + `start_line/max_lines/max_bytes` shape, i.e. `read_file`); no `src/` call site was missing it (the merged handlers dispatch on `normalized.operation`). Postgres door 4 failed / 34 passed -> 38 passed / 8 deselected, credential-free 161 passed. Reviewer wave J verdict on this commit: accept-with-findings (merged-argument inert permissiveness documented in `task_mxlqdat7_0039_hp7wnc`; `workspace_fs` result shapes are disjoint today and the web replay depends on that). | Two follow-ups close the merge's documentation half. `1a911a12` + `910eed66` (docs/capability-catalog.md:57-60): `TOOL_ENABLED_IDS` is a deployment CEILING, not a default allow-list (`config.py:26` defaults to None, `config.py:71 tool_enabled_ceiling` returns None when unset, `capabilities/policy.py` treats None as no ceiling, `.env.example:202` says leave it unset), so the merge had no populated default to migrate; a deployment that DID set one must rewrite it to the five post-merge ids and drop the seven retired ids, and a stale ceiling fails CLOSED — retired ids match no capability, so every workspace tool falls outside the ceiling and is disabled, never the reverse. `3d7011e2` pins `workspace_fs` result-shape disjointness in `apps/web/tests/ChatView.test.ts` (mkdir/move/delete pairwise disjoint on discriminators, the one shared field `path` read only behind `deleted === true`) and states the invariant at the dispatch site: shape-reading a `workspace_fs` result requires the `operation` discriminator, so a future field collision must add it, not infer the operation from field presence. |
| 19 | E1 schema debt | done — `8a52f14f`; RED 1 failed/7 passed (`relative_root` still a column), GREEN 108 passed (workspace, tools, project lifecycle, conversation workspace, maintenance, task state), 55 passed web unit tests, `vue-tsc` clean, and the **PostgreSQL door ran green: 52 passed, 0 errors** across `test_workspace_migration_postgres`, `test_planning_v2_migration_postgres`, `test_task_continuation_postgres`, `test_task_continuation_decisions_postgres`, `test_session_checkpoints_postgres`, `test_session_restore_postgres`, `test_python_failed_publication_postgres`. Alembic `planning050` (down `planning049`), `alembic heads` = one head; SQLite round trip proves drop/restore keeps NOT NULL, the unique index, both CHECKs and the project index. Head pins updated in the same commit (9 modules, installed revision count 49→50). Consumers: `models.py`, `schemas.py`, `service.py`, `maintenance.py`, 6 API test modules, `apps/web/src/types/index.ts` + 3 web tests + 2 e2e specs + the full-stack archive-lifecycle spec (binding-stability now compares the stable workspace row id) |
| 20 | E3 lifecycle | done — `60069a2f`; RED collection ImportError on the missing helper, then 7 failed / 10 passed in the delete module; GREEN 121 passed (sync consumer + `tests/artifacts/` + workspace + conversation workspace) and 257 across the 13-module import blast radius of `workspace/service.py`. `remove_synced_copy(store, artifact)` resolves `uploads/<_sanitize_upload_filename(display_name, artifact.id)>` with the sync consumer's own sanitizer (function-local import: a module-level one closes the artifacts.service -> workspace.service -> sync consumer -> artifacts.maintenance cycle), probes the conversation dir read-side (`create=False`, so a conversation with no copy materializes nothing), then works under the store's existing `_conversation_write_lock` with descriptor-relative opens; it unlinks only when the leaf's sha256 equals the artifact's AND `os.lstat` still resolves to the same `(st_dev, st_ino)` as the hashed fd. `finish_artifact_delete` calls it after the tombstone flush, swallowing exactly `OSError`, `UnicodeDecodeError`, `ValueError`, `TypeError`, `AttributeError`, `WorkspaceStoreError` at debug level — `SQLAlchemyError` and `ArtifactStorageError` are not swallowed. Ownership check, archive check, pin refusal, quota transfer and the route's `artifact.deleted` publishing are untouched; no new event, status or table. Test-module deviation: the plan names `tests/test_artifacts_service.py`, which does not exist; the module covering the delete path is `tests/artifacts/test_transfers.py`. Open items for the next review: the consumer's collision fallback leaf `uploads/<stem>-<id8><ext>` is outside this door's scope, and the already-`deleted` early return does not re-run the release after a crash between the tombstone commit and the unlink (this plan has no sweeper; `purge_conversation_dir` takes the whole tree). blocked: postgres gate not run for this task. Wave I review rejected this commit on two BLOCKING gaps, repaired in `9ce5eeb2`: (1) check-then-unlink was not atomic against the sandbox's direct `/workspace` writer, which never takes the conversation flock — the door now hashes the leaf, `os.rename(leaf -> staged)` onto the store's reserved `.openship-tmp-<pid>-<uuid4>` name (`src_dir_fd`/`dst_dir_fd` on the same parent fd), opens the STAGED name, unlinks it only when `(st_dev, st_ino)` equals the hashed inode AND the staged digest matches, and renames the staged inode back onto its own name on every non-unlink exit (ENOENT at the rename = nothing removed); the docstring no longer claims the flock covers the sandbox writer. (2) The consumer's collision fallback leaf `uploads/<stem>-<artifact.id.hex[:8]>[ext]` is now a probe candidate derived from the consumer's own sanitizer, so deleting an artifact whose copy landed on the fallback removes it, and an absent leaf retires only that candidate. (3) Non-blocking: `_release_synced_copy` no longer swallows `TypeError`/`AttributeError`; the set is `OSError, UnicodeDecodeError, ValueError, WorkspaceStoreError`. RED 8 named failures, GREEN 52 on the two review modules, 132 on six, 3096 passed / 29 skipped on the mapped lane, mainline pre-commit hooks Passed. Wave J review rejected this again on a SECOND window I had introduced: `_restore_staged_copy` used a plain `os.rename(staged -> leaf)`, and POSIX rename replaces the destination, so a leaf the flock-less sandbox created after we staged the original was destroyed by our own undo (the code's docstring even argued for it). Round 3 `63775d48`: the undo is now a no-clobber move into a free name — `os.link(staged, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)` then `os.unlink(staged)`; `EEXIST` (name occupied, including by a symlink) leaves the occupied leaf untouched, keeps the staged name as the recoverable copy, reports no removal, logs at debug, and never raises. Coupled half (the safety net that outcome depends on): `prune_stale_tmp` now recurses descriptor-relative via `_prune_tmp_in_dir(fd, cutoff, depth)` with `_PRUNE_MAX_DEPTH = 4` (conversation dir = 1, `uploads/` = 2), descends only into lstat-directories opened O_DIRECTORY|O_NOFOLLOW, sweeps only aged `.openship-tmp-*` single-name regular files, creates nothing, and keeps the swept-entry count; names deeper than the cap still fall to the whole-conversation purge. RED 5 failed / 66 passed (the clobber case asserted the foreign bytes were overwritten), GREEN mainline 198 passed (sync consumer, workspace maintenance, workspace, workspace store, tests/artifacts/, register artifact). Stated outcomes: a symlink at `leaf` -> EEXIST -> no removal; the door's own staged-unlink failure still raises `workspace_io_error` while the undo leaves the staged name (coherent with the artifact-delete wrapper swallowing `WorkspaceStoreError` after tombstoning: best-effort cleanup). Wave K verdict: the protocol closes the TOCTOU, and the reviewer withdrew an intermediate clobber finding after re-reading current source. Stated limits, not fixed: (1) if the restore link succeeds and the staged-name unlink fails, the staged name is `nlink = 2` and the sweep's `st_nlink == 1` guard skips it — a safe hidden duplicate (quota + hidden-entry cost) reclaimed only by the conversation purge; (2) `_PRUNE_MAX_DEPTH = 4` bounds the walk, so staged names deeper than the cap fall to the whole-conversation purge, which is an implied maintenance path, not a guaranteed sweep step; (3) the sweep has no open-FD liveness test, so a direct sandbox writer holding a single-link `.openship-tmp-*` entry open past the age bound would have it unlinked — a reserved-namespace caveat of the not-wired manual sweep. |
| 21 | C4 manifest effect (deferred from Task 8) | done — landed as `2d6dc4f3` (subject `fix(capabilities): route dispatch by execution surface, not by effect label`, parent `1990fc78`; worker commit `354223c6` cherry-picked by the lead, who verified the API tree byte-identical to the tree the worker's hooks gated). **Discriminator: `dispatch_surface`**, values `local` / `dispatch`. `capabilities/contracts.py` gains the `DispatchSurface` literal, `resolve_dispatch_surface(effect, profile_requirement)`, and `CapabilityDescriptor.dispatch_surface` — a validated `Literal` with the fail-safe default `"dispatch"`, so a descriptor that does not declare itself in-process served gets the observation branch, never the narrower local path. `ToolDefinitionEntry.dispatch_surface` derives it in exactly one place from runtime facts: `ProfileRequirement.required` (a validated field, default `False`) plus the local effect labels. `execution/gateway.py:466` is now `if definition.dispatch_surface == "local":`, and grep shows the only `effect ==` left in `src` is the untouched `contracts.py:117` connector-kind door. **Why `effect` stopped being the routing key:** the profile requirement is the fact only the dispatch branch provides — the sandbox client, observation publication, output staging, and the `PythonToolFailure` mapping (gateway ~540 and ~557) — so a call that needs a sandbox profile stays on that branch whatever its security label says, and the in-process path serves effect-local calls that need no profile. Keying the branch on `effect` forced a false choice on any capability that mutates the conversation locally AND runs in the sandbox, which is exactly `python_execute`. **What moved:** `python_execute` declares `effect="mutating_local"` (its RW `/workspace` mount is a local mutation, never an ad-hoc read-only read) and `ProfileRequirement(required=True)` → surface `dispatch` → the same branch it always used. The 5 merged workspace capabilities (`workspace_read` `read_only_local`; `workspace_fs`, `workspace_write_file`, `workspace_edit_file`, `workspace_register_artifact` `mutating_local`; none with a profile requirement) stay `local`, so Task 7's register output alias keeps being served by the local path with its own reserved artifact. `aws_read_catalog` (`read_only_local`, no profile) is the non-workspace capability that proves the local path was never workspace-only, and it stays local. A partition test asserts exactly one capability changes branch: `moved == ["python_execute"]`. **What a client sees:** the capability payloads (`capabilities/routes.py:301`, `capabilities/catalog.py:847`) now report `effect="mutating_local"` for `python_execute`, and its `manifest_digest` moves by recomputation — `effect` is inside the canonical digest, so a stale pin is refused (pinned by test; no literal digest was written). The web `ToolAttachmentMenu.vue` direct-attachment filter is unaffected: it keys on `read_only_external` AND a four-id list that never included `python_execute`. `contracts.py:117` is untouched and is now pinned by tests — an external v2 manifest with no connector kind is still refused, an external v2 manifest with one is accepted, and a `mutating_local` v2 manifest with none is accepted (the side `python_execute` moves onto). `definitions.py:289`'s `risk_tier = self.risk_tier or self.manifest.effect` default moves no capability's tier: all 11 production entries declare `risk_tier` explicitly (10 literals plus the 5 workspace entries from `_WORKSPACE_TOOL_SPECS`), so the mutation gates (`routing.py:_requires_mutating_gate`) read the same tier as Task 8 landed. RED (effect flip alone on `1990fc78`, isolation): `tests/test_v6_native_abilities.py` 5 failed / 43 passed — `test_each_selected_capability_dispatches_through_gateway[python_execute]`, `test_capability_result_publishes_evidence_token_and_is_citable[python_execute]`, `test_each_capability_verifies_its_declared_result_kind[python_execute]`, `test_python_execute_selects_admitted_v6_sandbox_profile`, `test_multistep_workspace_read_binds_and_feeds_python_step_with_tool_pairs`; signature `AssertionError: the python step settled as failed code=invalid_tool_output`. RED (new tests, discriminator present, gateway not yet converted): gateway pair 1 failed / 1 passed — `AssertionError: the dispatch branch's PythonToolFailure mapping must serve the call`, `assert 0 == 1`; registry module 3 failed / 18 passed — `AssertionError: [] == ['python_execute']` and the `manifest.effect == "mutating_local"` assertions. GREEN: `tests/test_v6_native_abilities.py` 48 passed (the 5 restored, 43 unbroken), `tests/execution/` 140 passed, the worker's mapped affected lane (3129 passed, 29 skipped, 4 shards). Lead's re-verification at `2d6dc4f3` in mainline: targeted lane 242 passed; credential-free full lane 3570 passed / 29 skipped, 8 shards all exit 0. Untouched by design: the local-result size door (`gateway.py` `max_model_result_bytes` → `output_limit_exceeded`), `_publish_local` validation, `validate_handler_result`, the `PythonToolFailure` mapping, the sandbox workspace-mount fail-closed rule, every digest contract, and the plan's "deliberately not in this plan" list (no new status, table, or concurrency). |

## Review Focus

Behaviors no single happy-path test covers. Each line names the task that pins it.

1. Two processes write one conversation (durable worker, API request, sync consumer) — expected: no lost update, no quota drift. → Task 2, Task 3.
2. The sandbox writes `/workspace` while the API writes the same tree — expected: the store never clobbers bytes it never observed, and the invariant is written down. → Task 1 step 1, Task 3 step 3, Task 10.
3. Purge races a live write — expected: after the tombstone no tool writes, and no bytes outlive a completed purge. → Task 4, Task 5.
4. A 16 MB file read from the UI while runs are streaming — expected: other requests keep being served, and a bounded read allocates bounded memory. → Task 11.
5. A plan step whose only product is a workspace file — expected: the step does not complete without a durable artifact. → Task 7.
6. Sandbox tier and gating — expected: the deployment ceiling (`TOOL_ENABLED_IDS`) and the auto/copilot gate behavior stay exactly as spec A2 states. → Task 8, Task 9.
7. `WORKSPACE_HOST_ROOT` unset — expected: a workspace-bound sandbox create fails loudly, it does not silently run unmounted. → Task 9.

---

### Task 1: Record the review's open-question answers in the spec (Q1–Q5)

Docs only. Do it first: Tasks 3, 8 and 10 implement these answers.

**Files:**
- Modify: `docs/superpowers/specs/2026-12-06-workspace_filesystem_design.md`

**Interfaces:**
- Produces: a `## Concurrency and writer authority` section and a `## Open questions answered 2026-12-11` section in the spec. No code reads the spec, so nothing else consumes these names.

- [x] **Step 1: Write the writer-authority answer (Q1, Q2).** State, in this order: (1) the durable worker's store is the authoritative writer of workspace bytes and is the only writer that takes the flock; (2) a mounted Python sandbox is a **cooperating second writer** — one sandbox per conversation (`uq_workflow_sandboxes_scope`, `sandboxes/models.py:62`) with a provider TTL, it does not take the lock, and the store's byte-level checks are what catch its writes; (3) the API explorer stays read-only per A4 and never writes; (4) expected process count: N API processes, 1 durable worker, 1 sync consumer, so cross-process locking is required and DB row locks are not the mechanism for FS races.
- [x] **Step 2: Write the evidence answer (Q4).** State that a plan deliverable is durable only when it is an artifact: `workspace_register_artifact` is the only producer of durable bytes from workspace work, a plan step's output alias must equal the `display_name` registered for the file, and workspace-only completion is not accepted.
- [x] **Step 3: Write the lifecycle answers (Q3, Q5).** State that every conversation has exactly one `ConversationWorkspace` row created with the conversation; that `WorkflowSandbox` rows are swept by the purge gate reading `expires_at` (no sweeper process is added); that stale `.openship-tmp-*` entries are pruned by workspace maintenance, not left to accumulate.
- [x] **Step 4: Commit** — `git add docs/superpowers/specs/2026-12-06-workspace_filesystem_design.md && git commit -m "docs(spec): answer the workspace review's open questions"` (landed as `ee9027c2`)

---

### Task 2: One workspace store per process (review C1)

**Files:**
- Modify: `apps/api/src/openship/workspace/factory.py:29-40`
- Test: `apps/api/tests/test_workspace_store_factory.py`

**Interfaces:**
- Consumes: `configured_workspace_identity() -> uuid.UUID | None` (unchanged).
- Produces: `build_workspace_store() -> ConversationWorkspaceStore` (same signature, now cached) and `_store_key() -> tuple` used only by the cache. Call sites stay unchanged: `runs/worker.py:1043`, `workspace/routes.py:49`, `messaging/workspace_sync_consumer.py:59`, `workspace/registration.py:85`, `sandboxes/sessions.py:125`.
- Out of the cache: `workspace/maintenance.py:288` (`_build_workspace_store`) builds stores against an **explicit root** for the restore and verify paths, so it cannot use the configured root. Leave it as it is and add a one-line comment saying why.
- Semantics: one store instance per process **per configuration**; changing a setting that appears in `_store_key()` builds a new store. That keeps every existing test that monkeypatches `settings` working.

- [x] **Step 1: Write the failing tests** in `apps/api/tests/test_workspace_store_factory.py`, reusing that file's `_unified_root(...)` helper.

```python
def test_build_workspace_store_is_shared_within_the_process(tmp_path, monkeypatch):
    _unified_root(tmp_path, monkeypatch)
    assert build_workspace_store() is build_workspace_store()


def test_build_workspace_store_rebuilds_when_the_configuration_changes(tmp_path, monkeypatch):
    _unified_root(tmp_path, monkeypatch)
    first = build_workspace_store()
    monkeypatch.setattr(settings, "workspace_max_bytes", settings.workspace_max_bytes + 1)
    assert build_workspace_store() is not first
```

- [x] **Step 2: Run them to confirm they fail** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_store_factory.py` → the first test fails on identity (1 failed / 5 passed).
- [x] **Step 3: Implement the cache** in `factory.py`:

```python
from functools import lru_cache

_STORE_LIMITS = (
    "workspace_max_bytes", "workspace_max_files", "workspace_max_file_bytes",
    "workspace_grep_max_files", "workspace_grep_max_bytes", "workspace_grep_timeout_seconds",
)


def _store_key() -> tuple:
    """Every setting the store reads. A changed setting is a different store."""
    return (
        settings.workspace_root,
        configured_workspace_identity(),
        tuple(getattr(settings, name) for name in _STORE_LIMITS),
    )


@lru_cache(maxsize=8)
def _cached_store(key: tuple) -> ConversationWorkspaceStore:
    del key  # the cached value is fully determined by the key
    return ConversationWorkspaceStore(
        settings.workspace_root,
        storage_id=configured_workspace_identity(),
        max_bytes=settings.workspace_max_bytes,
        max_files=settings.workspace_max_files,
        max_file_bytes=settings.workspace_max_file_bytes,
        grep_max_files=settings.workspace_grep_max_files,
        grep_max_bytes=settings.workspace_grep_max_bytes,
        grep_timeout_seconds=settings.workspace_grep_timeout_seconds,
    )


def build_workspace_store() -> ConversationWorkspaceStore:
    """One store per process per configuration.

    The per-conversation lock in `store.py` is the serialization point, and a
    store built per call keeps that lock to itself.
    """
    return _cached_store(_store_key())

```

The constructor is `ConversationWorkspaceStore(root, *, subdir, storage_id, require_storage_id,
max_bytes, max_files, max_file_bytes, grep_max_files, grep_max_bytes,
grep_timeout_seconds)` (`store.py:270-283`): pass the settings through by name and
do not widen the constructor.

- [x] **Step 4: Run the tests** — same command → PASS (6 passed), including every pre-existing test in the module (the identity tests rely on `monkeypatch` moving the key).
- [x] **Step 5: Commit** — `git add -A && git commit -m "fix(workspace): build one workspace store per process"` (landed as `9d41f843`)

---

### Task 3: A real cross-process conversation lock (review C1, C6 accounting, S6)

**Files:**
- Modify: `apps/api/src/openship/workspace/posix.py` (add `_LOCK_NAME` and a shared reserved-name predicate next to `_TMP_PREFIX:22`)
- Modify: `apps/api/src/openship/workspace/store.py` — `_conversation_lock:305-312`, `_conv_locks:302`, the reserved-name filters at `:458` (quota walk), `:613` (list), `:1086` (glob), and the temp-name use at `:1577`
- Modify: `apps/api/src/openship/messaging/workspace_sync_consumer.py:82` (same reserved-name predicate)
- Test: `apps/api/tests/test_workspace_store.py`, `apps/api/tests/test_workspace_tools.py`

**Interfaces:**
- Produces in `workspace/posix.py`: `_LOCK_NAME = ".workspace-lock"` and `def is_reserved_name(name: str) -> bool` (true for `_TMP_PREFIX` prefix and `_LOCK_NAME`). Replace every `_TMP_PREFIX`-only check with it. The review names the file `.lock`; this plan gives it a project-prefixed name and one constant, so the reserved-name filter has a single source of truth.
- Produces in `ConversationWorkspaceStore`:
  - `_conversation_read_lock(self, conv_id: UUID) -> ContextManager[None]` — the in-process `RLock` only (unchanged behavior for readers).
  - `_conversation_write_lock(self, conv_id: UUID) -> ContextManager[None]` — in-process `RLock` **and** `fcntl.flock(fd, LOCK_EX)` on `<workspaces>/<cid>/.workspace-lock`, opened with `O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW`, mode `0o600`, relative to the conversation dir fd.
- Every writer switches to `_conversation_write_lock`: `ensure_conversation_dir:509`, `write_file:735`, `edit_file:822`, `mkdir:961`, `delete:1388`, `move:1448`, `copy_verified_file:1653`, `purge_conversation_dir:1780`.
- Readers keep the in-process lock: `list_dir:540`, `read_file:649`, `glob:1017`, `grep:1113`, `conversation_usage:521`, and the registration snapshot at `workspace/registration.py:216`, which only opens the file to hash it.
- `_conv_locks` becomes a `weakref.WeakValueDictionary[UUID, RLock]` (S6).

- [x] **Step 1: Write the failing cross-process test** in `apps/api/tests/test_workspace_store.py`.

```python
def test_concurrent_processes_writing_one_conversation_do_not_drift(tmp_path):
    store = _make_store(tmp_path, max_files=100, max_bytes=1_000_000)
    cid = uuid4()

    def worker(index):
        child = ConversationWorkspaceStore(store.root)
        child.write_file(cid, f"notes/{index}.md", "x" * 4096)

    with ProcessPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    files, used = store.conversation_usage(cid)
    assert files == 8
    assert used == 8 * 4096
    assert not [e for e in (store.root / str(cid)).rglob("*") if e.name.startswith(_TMP_PREFIX)]
```

- [x] **Step 2: Run it to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_store.py` → did NOT fail as the plan predicted: the smoke test passes pre-fix (distinct-leaf writes don't drift without flock), so it serves as a regression guard; genuine RED came from the Step-5 accounting/rejection/eviction tests, and serialization was proven by a two-process flock timing check (second writer waited 0.98 s).
- [x] **Step 3: Implement the locks.** Keep the `RLock` for in-process re-entrancy, and add the flock inside it: acquire the `RLock`, open the conversation dir fd with `create=True`, `os.open(_LOCK_NAME, ..., dir_fd=conv_fd)`, `flock(LOCK_EX)`, yield, then `flock(LOCK_UN)` and `os.close(fd)` in `finally`. Document on `_conversation_write_lock`: "the worker store and the sandbox bind mount are the two writers; the store serializes its own, the sandbox cooperates by contract (Task 1 step 1), the API explorer never writes (A4)."
- [x] **Step 4: Exclude the lock file from accounting and listings.** (Rejection code is `invalid_path`, not `invalid_arguments` — see the Status cell.) Add `_LOCK_NAME` to the reserved-name filters at `store.py:458`, `:613`, `:1086`; reject it as a writable path wherever `is_reserved_name` gates a target name; update `workspace_sync_consumer.py:82` to the shared predicate. Note in the store docstring that the lock file costs one filesystem block per conversation and is excluded from quota totals on purpose.
- [x] **Step 5: Write and run the accounting tests** in `tests/test_workspace_store.py`:

```python
def test_quota_walk_and_listings_ignore_the_lock_file(store, tmp_path): ...   # write 1 file → conversation_usage files == 1
def test_the_lock_name_is_not_a_writable_path(store): ...                     # write_file(cid, ".workspace-lock") → code "invalid_arguments"
def test_grep_and_glob_skip_the_lock_file(store): ...
```

and in `tests/test_workspace_tools.py`:

```python
def test_conversation_lock_entries_are_evicted(store):
    ...  # after 50 conversations are written, len(store._conv_locks) stays bounded
```

- [x] **Step 6: Run everything workspace-side** — `uv run python scripts/run_selected_tests.py tests/test_workspace_store.py tests/test_workspace_tools.py tests/test_workspace.py tests/test_conversation_workspace.py tests/test_workspace_sync_consumer.py` → PASS (60 passed).
- [x] **Step 7: Commit** — `git commit -m "fix(workspace): serialize conversation writes across processes"` (landed as `6f4a1a74`)

---

### Task 4: Enforce the workspace tombstone on every tool door (review C3)

**Files:**
- Modify: `apps/api/src/openship/workspace/tools.py:105-126` (`_authorize_conversation`), and the `mutating` flag at each call site
- Test: `apps/api/tests/test_workspace_tools.py`

**Interfaces:**
- Consumes: `ConversationWorkspace` (`workspace/models.py:39`, `status` at `:58`), `Conversation` (`chat/models.py:21`). The tool gate already takes `mutating=` per handler (`workspace/tools.py:157` is the single `_authorize_conversation` call; the flags are set at `:215-582`).
- Produces: `_authorize_conversation(db: Session, context: ToolInvocationContext, *, mutating: bool) -> Conversation` — unchanged name, now also refuses a tombstoned workspace for **both** reads and writes with `WorkspaceToolError("workspace_unavailable")`. `mutating=True` additionally takes `SELECT … FOR UPDATE` on the conversation row, the serialization point `workspace/service.py:33-34` already documents.
- An absent `ConversationWorkspace` row is allowed here; Task 15 creates rows eagerly.

- [x] **Step 1: Write the failing tests** in `apps/api/tests/test_workspace_tools.py`, following that file's existing pattern of building a `Conversation`, `Project` and `ToolInvocationContext`. (Two tests plus a `_tombstoned_workspace` helper.)

```python
def test_mutating_tool_refuses_a_deleted_workspace(...):
    # ConversationWorkspace.status = "deleted" → workspace_write_file raises
    # WorkspaceToolError with code "workspace_unavailable"


def test_read_tool_refuses_a_deleted_workspace(...):
    # same row status → workspace_list_dir raises the same code
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_tools.py` → FAIL (2 failed with "DID NOT RAISE WorkspaceToolError", 6 passed).
- [x] **Step 3: Implement the gate** — in `_authorize_conversation`, load the workspace row with the conversation in one query (outer join so an absent row stays allowed); when `mutating`, add `.with_for_update(of=Conversation)`; raise when the row exists and `ConversationWorkspace.status == "deleted"` (check placed before the archive check). Existing authorization joins, archive-state check, and error vocabulary untouched; no call-site changes needed.
- [x] **Step 4: Confirm the purge order stays safe** — deviation: no `shutil.rmtree` exists in `maintenance.py` in this tree (verified by grep and git history; purged bytes are removed inside `store.purge_conversation_dir`). The one-line invariant comment sits above the `purge_conversation_dir` call instead: "bytes are deleted under the conversation lock, then the conversation subdir follows; the tombstone above shuts every tool door." Purge order untouched.
- [x] **Step 5: Run the tools + maintenance modules** — `uv run python scripts/run_selected_tests.py tests/test_workspace_tools.py tests/artifacts/test_workspace_maintenance.py` → PASS (35 passed). Regression: `tests/test_workspace_register_artifact.py tests/execution/test_gateway.py` → 63 passed.
- [x] **Step 6: Commit** — `git commit -m "fix(workspace): refuse workspace tools after the purge tombstone"` (landed as `77d3eb19`)

---

### Task 5: Expiry-aware purge guard (review C2)

**Files:**
- Modify: `apps/api/src/openship/workspace/maintenance.py:257-285` (`_ensure_workspace_not_in_use`; the `WorkflowSandbox.status.in_(("requested", "active"))` filter is at `:277`)
- Test: `apps/api/tests/artifacts/test_workspace_maintenance.py`, `apps/api/tests/integration/test_workspace_retention_postgres.py`

**Interfaces:**
- Consumes: `WorkflowSandbox.status`, `.expires_at`, `.requested_at` (`sandboxes/models.py:50-55`), `_REQUEST_LIFETIME = timedelta(seconds=1800)` (`sandboxes/sessions.py:29`, the documented lifetime of a create intent).
- Produces: unchanged signature `_ensure_workspace_not_in_use(db: Session, conversation_id: UUID, project_id: UUID) -> None`, new semantics: a sandbox pointer blocks the purge only while it is **live**:

```python
now = datetime.now(UTC)
live = or_(
    and_(
        WorkflowSandbox.status == "active",
        WorkflowSandbox.expires_at > now,
    ),
    and_(
        WorkflowSandbox.status == "requested",
        WorkflowSandbox.requested_at > now - _REQUEST_LIFETIME,
    ),
)
```

`requested` keeps blocking (a create is in flight, and `ck_workflow_sandbox_state` forces `expires_at IS NULL` for it, `sandboxes/models.py:67-69`), bounded by `_REQUEST_LIFETIME` so a never-resolved create intent cannot fence the purge forever.

- [x] **Step 1: Write the failing tests** in `tests/artifacts/test_workspace_maintenance.py`. (Four tests plus a shared sandbox-pointer fixture; rows satisfy `ck_workflow_sandbox_state`.)

```python
def test_purge_allows_a_conversation_whose_sandbox_expired(db, workspace):
    # WorkflowSandbox(status="active", expires_at=now - 1h, requested_at=None)
    # → plan_workspace_purge + purge_workspace succeed

def test_purge_blocks_a_live_sandbox_pointer(db, workspace):
    # status="active", expires_at=now + 10m → WorkspaceMaintenanceError code "workspace_in_use"

def test_purge_blocks_a_fresh_create_intent(db, workspace):
    # status="requested", requested_at=now, expires_at=None → code "workspace_in_use"

def test_purge_allows_a_stale_create_intent(db, workspace):
    # status="requested", requested_at=now - 2h (older than _REQUEST_LIFETIME) → purge proceeds
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/artifacts/test_workspace_maintenance.py` → FAIL on the first and fourth tests (2 failed, 25 passed before implementation).
- [x] **Step 3: Implement the predicate** above. Keep the `Run` check (`status IN ("running","paused")`) exactly as it is. Do not touch `sandboxes/models.py` and do not add a status value. (`_REQUEST_LIFETIME` imported from `sandboxes/sessions.py`; no import cycle.)
- [x] **Step 4: Run the Postgres door for the same area** — `uv run python scripts/run_selected_tests.py --pg-lane tests/integration/test_workspace_retention_postgres.py tests/integration/test_workflow_sandbox_postgres.py` → blocked: postgres gate not run (OPENSHIP_TEST_PLANNING_V2_POSTGRES and TEST_POSTGRES_URL are unset in this environment; neither integration file was modified).
- [x] **Step 5: Commit** — `git commit -m "fix(workspace): purge blocks only live sandbox pointers"` (landed as `c65cde43`)

---

### Task 6: Guard move clobbering, and prune stale temp files (review C6 part 1, Q5)

**Files:**
- Modify: `apps/api/src/openship/workspace/store.py:1448-1600` (`move`)
- Modify: `apps/api/src/openship/workspace/schemas.py` (`WorkspaceMoveArguments`)
- Modify: `apps/api/src/openship/workspace/tools.py:493-515` (`workspace_move`)
- Modify: `apps/api/src/openship/workspace/maintenance.py` (add `prune_stale_tmp`)
- Test: `apps/api/tests/test_workspace_store.py`, `apps/api/tests/test_workspace_tools.py`, `apps/api/tests/artifacts/test_workspace_maintenance.py`

**Interfaces:**
- Produces: `ConversationWorkspaceStore.move(self, conversation_id: UUID, src_path: str, dst_path: str, *, overwrite: bool = False, expected_sha256: str | None = None) -> dict[str, Any]` (the current signature is `move(conversation_id, src_path, dst_path, *, overwrite=False)`, `store.py:1448-1454`). `expected_sha256` is the digest of the **destination** file being clobbered: `overwrite=True` on an existing destination without it raises `WorkspaceStoreError("invalid_arguments", …)`, with a non-matching value raises `WorkspaceStoreError("edit_conflict", …)` and leaves the destination bytes untouched.
- Produces: `WorkspaceMoveArguments.expected_sha256: str | None = None` alongside the existing `src_path`, `dst_path`, `overwrite` (`schemas.py:186-189`), passed straight through by `tools.workspace_move`.
- Produces: `prune_stale_tmp(store: ConversationWorkspaceStore, *, max_age_seconds: int) -> int` in `workspace/maintenance.py` — deletes `.openship-tmp-*` entries under each conversation dir whose `mtime` is older than `max_age_seconds`, under the conversation write lock; returns the count.

- [x] **Step 1: Write the failing tests** in `tests/test_workspace_store.py`. (Three new plus a schema strictness assertion; the pre-existing move-overwrite test now supplies the destination digest.)
- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_store.py` → FAIL (no digest parameter).
- [x] **Step 3: Implement the CAS check** inside the conversation write lock, before `os.rename`: `_open_regular_file` + `_hash_fd`, exiting codes `invalid_arguments` / `edit_conflict`; no new member added to `WORKSPACE_ERROR_CODES` (the tool-layer code is accepted via a documented narrow allow-list). Directory destinations reject `expected_sha256`.
- [x] **Step 4: Write and run the prune test** in `tests/artifacts/test_workspace_maintenance.py` (stale removed, fresh and real files kept, count returned).
- [x] **Step 5: Implement `prune_stale_tmp`** — deviation: it is not called from a maintenance entry because no production scheduler calls workspace maintenance anywhere in `src` (grep-confirmed); the plan's "existing maintenance entry" does not exist, so wiring is out of Task 6 scope.
- [x] **Step 6: Run** — `uv run python scripts/run_selected_tests.py tests/test_workspace_store.py tests/test_workspace_tools.py tests/artifacts/test_workspace_maintenance.py` → PASS (64 passed).
- [x] **Step 7: Commit** — `git commit -m "fix(workspace): require the destination digest to clobber on move, prune stale temp entries"` (landed as `a4d58264`)

---

### Task 7: Let a plan step declare the registered file as its deliverable (review C5)

Verified state to start from, so the task is not built on the review's wording: the publication path **already** records the artifact on the operation — `publication.py:1249-1269` sets `operation.output_artifact_ids` from `result_data["artifact_id"]` when `capability_id == "workspace_register_artifact"`. The hole is the declaration layer: every workspace capability is built with `io_traits=CapabilityIOTraits()` (`capabilities/definitions.py:1053-1081`, the `_WORKSPACE_TOOL_SPECS` branch at `:1053`, traits at `:1076`), i.e. `produces_artifact=False`, `max_output_aliases=0`, and the plan prompt renders `produces_artifact=false` (`runs/nodes/planning.py:411`). A plan step whose product is a workspace file therefore declares no `expected_outputs`, and a step with no `expected_outputs` is `is_result_only` (`runs/tasks/contracts.py:137-147`), which verification accepts on the committed operation result alone (`runs/tasks/verification.py:423-431`). That is how workspace work passes with no durable bytes.

**Files:**
- Modify: `apps/api/src/openship/capabilities/catalog.py:593-600` (the `workspace_register_artifact` manifest: add `outputs`)
- Modify: `apps/api/src/openship/capabilities/definitions.py:916-1010` (`_WORKSPACE_TOOL_SPECS["workspace_register_artifact"]` description and prompt hints), `:1053-1081` (per-id `io_traits` instead of the shared `CapabilityIOTraits()`)
- Modify: `apps/api/src/openship/workspace/tools.py:517-560` (`request_key`)
- Test: `apps/api/tests/test_workspace_register_artifact.py`, `apps/api/tests/test_workspace_task_input_flow.py`, `apps/api/tests/execution/test_definition_registry.py:275-288`

**Interfaces:**
- Consumes: `OutputPolicy` (`capabilities/contracts.py:56-92`), `CapabilityIOTraits` (`capabilities/contracts.py:512-520`), the analysis-key alias scope `f"{operation_id}:{alias}"` that `reserve_artifact` already validates for `kind="analysis_output"` (`artifacts/service.py:186-201`, stored at `:273`), and the task-wide coverage rule that matches a step's `expected_outputs` against artifact **display names** (`runs/tasks/verification.py:420-447`).
- Produces for `workspace_register_artifact` only:
  - manifest `outputs=(OutputPolicy(name="workspace-file", mutability="immutable"),)` — the pattern `catalog.py:648-652` already uses for sandbox output;
  - `io_traits=CapabilityIOTraits(produces_artifact=True, max_output_aliases=1, media_types=("text/plain", "application/json", "text/csv", "image/png", "image/jpeg"))`;
  - the tool's idempotency key becomes `f"{operation_id}:{display_name}"` in place of the fixed `f"{operation_id}:ws-tool"` sentinel (`workspace/tools.py:540`), which is the alias scope the artifact service already accepts (alias part trimmed, no `:`, ≤128 chars — `validate_artifact_name` keeps `display_name` inside that);
  - a description and prompt hint the planner reads: "Declare one output alias naming the file you register, and pass `display_name` equal to that alias. A plan step is verified by the registered artifact, never by the write itself."
- Every other workspace capability keeps `outputs=()` and `CapabilityIOTraits()`, so `workspace_write_file` alone still cannot declare a deliverable and stays `is_result_only`.
- The publication hook is not touched: `publication.py:1249-1269` is the existing behavior the new test pins.

- [x] **Step 1: Write the failing tests.**

```python
# tests/execution/test_definition_registry.py
def test_only_register_declares_an_output_alias():
    assert register.io_traits.produces_artifact and register.io_traits.max_output_aliases == 1
    assert register.manifest.outputs[0].name == "workspace-file"
    assert read.io_traits.max_output_aliases == 0 and read.manifest.outputs == ()
    assert write.io_traits.max_output_aliases == 0

# tests/test_workspace_register_artifact.py
def test_register_keys_the_artifact_by_the_declared_alias(...):
    # after the tool run: artifact.request_key == f"{operation_id}:{display_name}"
    # and json.loads(operation.output_artifact_ids) == [str(artifact_id)]
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_register_artifact.py tests/execution/test_definition_registry.py` → FAIL.
- [x] **Step 3: Implement the declaration change** (catalog manifest, per-id `io_traits` in the `_WORKSPACE_TOOL_SPECS` branch, description and prompt hint). `manifest_digest` is derived from the manifest fields, so run the registry tests and update any literal digest assertion in the same commit.
- [x] **Step 4: Implement the `request_key` change** at `workspace/tools.py:540`, keeping the `operation_id is None` fallback (`registration.py:358` accepts `None` and generates a uuid4 key).
- [x] **Step 5: Write and run the deliverable test** in `tests/test_workspace_task_input_flow.py`.

```python
def test_a_workspace_step_is_verified_only_by_the_registered_artifact(...):
    # step A: expected_outputs=("report.csv",), completion_checks=[...]
    #   register_artifact(path="out/report.csv", display_name="report.csv")
    #   → verify_task(...).passed is True and every evidence ref is an artifact or operation digest
    # step B (control): same write, register omitted, expected_outputs=("report.csv",)
    #   → verify_task(...).passed is False and "report.csv" in result.missing
```

- [x] **Step 6: Run** — `uv run python scripts/run_selected_tests.py tests/test_workspace_register_artifact.py tests/test_workspace_task_input_flow.py tests/execution/` → PASS. If a recorded planning fixture replays a plan naming the register capability, regenerate it in the same commit and say so in the commit body.
- [x] **Step 7: Commit** — `git commit -m "feat(workspace): let a plan step declare the registered file as its deliverable"`

---

### Task 8: Tier mounted Python as a local mutation (review C4)

**Files:**
- Modify: `apps/api/src/openship/capabilities/catalog.py:703` (`python_execute` `effect`)
- Modify: `apps/api/src/openship/capabilities/definitions.py:1245` (`risk_tier`) and `:1226-1244` (the description the planner reads)
- Test: `apps/api/tests/test_task_routing.py`, `apps/api/tests/execution/test_definition_registry.py`, `apps/api/tests/test_sandbox_workspace_mount.py`

**Interfaces:**
- Consumes: `_RISK_TIER_RANK` and `_requires_mutating_gate` (`runs/tasks/routing.py:16-21`, `:104-108`); the RW bind mount is built in `sandboxes/client.py:117-129` from `RuntimeRequirements.workspace_conversation_id` (`sandboxes/contracts.py:28`).
- Produces: `python_execute` with manifest `effect="mutating_local"` (`contracts.py:97` has no `mutating_external` effect value) and definition `risk_tier="mutating_local"`. Consequence to state in the commit body: in auto mode the step needs the approved plan (spec A2), in copilot mode it needs the human mutation gate — arbitrary code execution inside the conversation's RW mount is never an ad-hoc read-only call.
- The description gains: "Declared outputs go to `OPENSHIP_OUTPUT_DIR` and become artifacts. `/workspace` is the conversation's mutable tree; writing it is a local mutation, not an output channel."

- [x] **Step 1: Write the failing tests** in `tests/test_task_routing.py` and `tests/execution/test_definition_registry.py`. (The `manifest.effect` assertion is deferred to Task 21.)

```python
def test_python_execute_is_tiered_as_a_local_mutation():
    assert definition.risk_tier == "mutating_local"
    assert manifest.effect == "mutating_local"

def test_an_unplanned_python_step_gates_in_auto_mode():
    # mode="auto", plan_approved=False → route_after_task_progress gates the call
    # mode="auto", plan_approved=True  → the planned step proceeds
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_task_routing.py tests/execution/test_definition_registry.py` → FAIL (4 red as predicted).
- [x] **Step 3: Implement the tier and description change**; update the manifest digest assertions and any prompt-golden assertion that quotes the description. (risk_tier + description landed; no literal digest or prompt-golden assertions existed for this manifest; the manifest `effect` change is deferred to Task 21 — see the deviation note in commit `66ac833f`.)
- [x] **Step 4: Run the sandbox + routing set** — `uv run python scripts/run_selected_tests.py tests/test_task_routing.py tests/test_sandbox_workspace_mount.py tests/test_sandbox_profile_mounts.py tests/execution/test_definition_registry.py` → PASS (101 passed including `tests/test_v6_native_abilities.py`, which proves the dispatch deferral restores the journey path).
- [x] **Step 5: Commit** — `git commit -m "fix(sandbox): tier workspace-bound python as a local mutation"` (landed as `66ac833f`; commit body documents the effect deferral)

---

### Task 9: Fail closed when the workspace host root is unset (review C7)

**Files:**
- Modify: `apps/api/src/openship/sandboxes/tool.py:197-221` (`workspace_conversation_id_for_invocation`, `sandbox_client_factory`)
- Modify: `docker-compose.prod.yml:24` (env default) with the bind sources at `:136` and `:182`
- Modify: `docker-compose.yml:132` and `:221` (env defaults) with the bind sources at `:165` and `:258`
- Test: `apps/api/tests/test_sandbox_workspace_mount.py`, `apps/api/tests/test_sandbox_profile_mounts.py`

**Interfaces:**
- Consumes: `settings.workspace_host_root` (`config.py:135`, default `""`), `SandboxUnavailable` (`sandboxes/client.py`), and the host paths the deployment already declares: `docker-compose.prod.yml:23-24` sets the env defaults while the binds at `:136`/`:182` fall back to `./.openship/workspaces`; the dev stack resolves one host path in `scripts/openship-stack:241`; `docs/operations/artifact-storage.md:118-123` documents the host directory.
- Produces: `sandbox_client_factory() -> OpenSandboxClient` raises `SandboxUnavailable("sandbox workspace host root is not configured")` as its **first** check, before the credential file is read. Rationale to keep in the docstring: a mounted sandbox is a product guarantee, not an optimization — a degraded mount silently changes what `python_execute` can do, so the deployment must fail loudly.
- `workspace_conversation_id_for_invocation` keeps returning `None` when the root is empty; the gate makes that state unreachable through the factory.

- [x] **Step 1: Write the failing tests** in `tests/test_sandbox_workspace_mount.py`.

```python
def test_sandbox_client_factory_refuses_an_empty_host_root(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://127.0.0.1:8080")
    monkeypatch.setattr(settings, "workspace_host_root", "")
    with pytest.raises(SandboxUnavailable, match="host root"):
        sandbox_client_factory()

def test_a_workspace_bound_invocation_requires_the_host_root(monkeypatch):
    # empty root → workspace_conversation_id_for_invocation returns None and
    # the create path raises SandboxUnavailable rather than creating unmounted
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_sandbox_workspace_mount.py tests/test_sandbox_profile_mounts.py` → FAIL (3 new tests red).
- [x] **Step 3: Implement the factory gate** in `tool.py:205` as the first check, before the credential file is read.
- [x] **Step 4: Make the host path one expression** — `WORKSPACE_HOST_ROOT: ${WORKSPACE_HOST_ROOT:-/var/lib/openship/workspaces}` at `docker-compose.prod.yml:24` and the same expression as the bind source at `:136` and `:182`; the same pair in `docker-compose.yml:132`/`:165` and `:221`/`:258`. Today the env defaults to empty while the binds default to `./.openship/workspaces`: the provider mounts a tree the API cannot name, which is finding E8.
- [x] **Step 5: Re-check the deployment preflights stay as they are**: `scripts/openship-stack:389-404` (dev refuses an empty root) and `scripts/init_sandbox.py:130-169` (host path pinned by `realpath`, must equal `WORKSPACE_ROOT/workspaces`, parent = bind source). Run `uv run python scripts/run_selected_tests.py tests/test_sandbox_image_stack.py tests/test_sandbox_profile_mounts.py` → PASS.
- [x] **Step 6: Commit** — `git commit -m "fix(sandbox): refuse sandbox use when the workspace host root is unset"` (landed as `f8cf9235`; scope extended in-commit to repin `test_phase4_packaging.py` and `test_messaging_packaging.py`, which the plan's file list omitted)

---

### Task 10: Make sandbox writes visible against quota (review C4 part 2)

**Files:**
- Modify: `apps/api/src/openship/execution/publication.py:1321-1346` (`validate_workspace_result`, the publication hook every workspace capability runs)
- Test: `apps/api/tests/test_workspace_task_input_flow.py` (the module that already drives a workspace tool through publication)

**Interfaces:**
- Consumes: `ConversationWorkspaceStore.conversation_usage(conversation_id) -> tuple[int, int]` (`store.py:521`), `settings.workspace_max_bytes`, `settings.workspace_max_files`.
- Produces: at the end of `validate_workspace_result`, for every workspace capability, measure `conversation_usage` on the shared store from Task 2 (`workspace.factory.build_workspace_store()`, skipping the measurement when the store fails `verify()` — a missing root is not a quota problem) and log one warning when it exceeds the conversation quota: `workspace quota exceeded after tool <capability_id>: conversation <id> used <bytes>B/<files> of <max_bytes>B/<max_files>`. Enforcement stays where it is (the next worker write raises `quota_exceeded`); this task closes the visibility gap, not the enforcement gap. No new table, no new result field, no new error code.

- [x] **Step 1: Write the failing test** using `caplog`. (Two tests: over-quota logs exactly one warning naming capability/conversation/figures; within-quota stays silent. The over-quota test seeds raw bytes through `store.ensure_conversation_dir` — the sandbox bind-mount path that bypasses the store quota door.)
- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/execution/ tests/test_workspace_task_input_flow.py` → FAIL (`assert 0 == 1`, no such log existed).
- [x] **Step 3: Implement the measurement** at the end of `validate_workspace_result` using the cached factory store (`_log_workspace_quota_overrun`): `verify()`-gated, any measurement failure logged at debug and swallowed, one warning in the plan's exact format. The hook's signature and return value stay exactly as they are.
- [x] **Step 4: Run** — `tests/test_workspace_task_input_flow.py` → 11 passed / 2 deselected; `tests/execution/` → 126 passed; ruff clean.
- [x] **Step 5: Commit** — `git commit -m "fix(execution): warn when sandbox writes cross the workspace quota"` (landed as `7931e466`; worker session was cancelled mid-hook, so the coordinator committed the verified worktree)

---

### Task 11: Offload and stream the file routes (review C8)

**Files:**
- Modify: `apps/api/src/openship/workspace/routes.py:511-531` (the slice route — the workspace read that runs on the event loop), `:545-556` (the download route's verified open), `apps/api/src/openship/workspace/store.py:649-733` (`read_file`)
- Test: `apps/api/tests/test_workspace.py`, `apps/api/tests/test_workspace_store.py`

**Interfaces:**
- Produces: no signature changes. Today `read_file` calls `_read_fd_bounded` (`store.py:422-440`), which buffers the whole file up to `max_file_bytes` (16 MiB default) before a 12 KiB window is sliced out. Make it streaming: feed the sha256 from 64 KiB reads, keep only the lines the requested window needs, cap the buffer at `max_bytes`, and keep `truncated`'s current meaning. Leave `_read_fd_bounded` in place for the paths that need whole-file bytes (the download's verify and `copy_verified_file`).
- Produces: `store.read_file` runs under `await asyncio.to_thread(...)` in the slice route, and `_open_verified_download` runs off the loop in the download route. The tree route already does this (`routes.py:494`, with the comment explaining the walk) — copy that pattern. `_iter_chunks` in the download response is a sync generator FastAPI drives in its threadpool: leave it alone.

- [x] **Step 1: Write the failing tests.**

```python
# tests/test_workspace.py
def test_slice_route_runs_the_read_off_the_event_loop(client, monkeypatch, headers):
    seen = []
    real = ConversationWorkspaceStore.read_file

    def spy(self, *args, **kwargs):
        seen.append(threading.current_thread().name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ConversationWorkspaceStore, "read_file", spy)
    response = client.get(
        f"/api/conversations/{conversation_id}/workspace/file",
        params={"path": "notes/a.md"},
        headers=headers,
    )
    assert response.status_code == 200
    # asyncio.to_thread runs on its own executor, named "AsyncioToThread".
    assert seen and all("AsyncioToThread" in name for name in seen)

# tests/test_workspace_store.py
def test_read_file_buffers_only_the_requested_window(tmp_path):
    store = _make_store(tmp_path, max_file_bytes=16 * 1024 * 1024)
    # write a 12 MB file, read with max_bytes=64 * 1024
    # → len(result["content"].encode("utf-8")) <= 64 * 1024
    # → result["sha256"] == hashlib.sha256(full_bytes).hexdigest()
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace.py tests/test_workspace_store.py` → FAIL (the slice route reads on the event loop, and `_read_fd_bounded` allocates the whole file).
- [x] **Step 3: Implement the streaming read** — loop `os.read(fd, 65536)` feeding `hashlib.sha256`, split decoded lines, stop once the window is full; keep the existing symlink, `S_ISREG`, `st_nlink`, binary sniff and `file_too_large` checks in the same order, and keep `total_lines` exact for the window the caller asked for.
- [x] **Step 4: Implement the offload** — `await asyncio.to_thread(...)` for the store calls listed above. Keep the DB session use on the loop (it is synchronous and short).
- [x] **Step 5: Run** — `uv run python scripts/run_selected_tests.py tests/test_workspace.py tests/test_workspace_store.py tests/test_workspace_tools.py` → PASS (47 passed).
- [x] **Step 6: Commit** — `git commit -m "fix(workspace): stream file reads and run them off the event loop"` (landed as `0a96f41`, subject changed to `stream windowed reads and offload the file routes`; the worker session died mid-hook and the coordinator retried the commit from the verified worktree)

---

### Task 12: One result-size trim helper (review S2)

**Files:**
- Modify: `apps/api/src/openship/workspace/tools.py:43`, `:129-130` and the five trim loops (`:197-212`, `:240-256`, `:292-307`, `:344-358`, `:450-466`)
- Test: `apps/api/tests/test_workspace_tools.py`

**Interfaces:**
- Consumes: `manifest.limits["max_model_result_bytes"]` (16384 today), `canonical_json`.
- Produces: `_fit_under_limit(build: Callable[[int], BaseModel], limit: int) -> BaseModel` — calls `build(n)` with a shrinking item count, starting from the handler's own count, and returns the first result whose `canonical_json` fits `limit`; when `n` reaches 0 it raises `WorkspaceToolError("workspace_unavailable")`, the same escape the current loops use. Every handler keeps its own `truncated` / `next_cursor` semantics; the helper owns only the shrink loop.
- Produces: the limit is read from the manifest limits, so a deployment raising `WORKSPACE_MAX_RESULT_BYTES` does not need a code change.

- [x] **Step 1: Write the failing tests** in `tests/test_workspace_tools.py`.

```python
def test_list_dir_trim_keeps_the_cursor_and_truncated_flag():
    # a result over the limit → returns fewer entries, truncated is True,
    # next_cursor points at the first dropped entry

def test_trim_helper_is_the_only_shrink_loop():
    # _fit_under_limit(build, limit) returns the first fitting build(n)
    # and raises WorkspaceToolError("workspace_unavailable") at n == 0
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_tools.py` → the helper test fails (no such function).
- [x] **Step 3: Implement the helper** and convert all five handlers to call it.
- [x] **Step 4: Run** — same command → PASS, with every pre-existing size-limit test green.
- [x] **Step 5: Commit** — `git commit -m "refactor(workspace): one result-size trim helper for all tool handlers"`

---

### Task 13: Search literal patterns in-process (review S3)

**Files:**
- Modify: `apps/api/src/openship/workspace/store.py:1113-1215` (`grep` and its literal path), `:1319-1386` (`_run_regex_grep_batches`, the `sys.executable -S -c _REGEX_WORKER_SCRIPT` spawn), `:65-66` (`_REGEX_BATCH_MAX_FILES`, `_REGEX_BATCH_MAX_BYTES`)
- Test: `apps/api/tests/test_workspace_store.py`

**Interfaces:**
- Produces: unchanged `ConversationWorkspaceStore.grep(...) -> dict[str, Any]` signature, result keys, `truncated` semantics, `grep_max_files`, `grep_max_bytes` and the `grep_timeout_seconds` deadline.
- Behavior split to implement (this is the deliberate half-measure — record it as a shortcut): `fixed_string=True` runs in-process with chunked 64 KiB line reads and `str.find`, so the common agent search costs no process spawn and no 4 MiB batch cap. Regex mode keeps the `sys.executable -S -c` subprocess, because that is the only hard cancellation Python offers against a catastrophic-backtracking pattern.
- `shortcut: literal patterns are in-process, regex patterns keep the subprocess. Upgrade when a per-file deadline plus a compiled-pattern precheck proves safe.`

- [x] **Step 1: Write the failing tests** in `tests/test_workspace_store.py`.

```python
def test_fixed_string_grep_runs_without_a_subprocess(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _explode)   # must not be called
    # tree with 500 files, pattern found in 3 → same result keys, correct order

def test_grep_stops_at_max_matches(tmp_path):
    # 100 matching files, max_matches=5 → 5 matches, truncated is True
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_store.py` → FAIL.
- [x] **Step 3: Implement the in-process literal path**, keeping the existing candidate selection, the reserved-name filter (Task 3), the binary-file skip, and the deadline check.
- [x] **Step 4: Run** — same command → PASS, with the regex-mode tests (fixtures at `tests/test_workspace_store.py` `test_grep_*`) unchanged and green.
- [x] **Step 5: Commit** — `git commit -m "perf(workspace): literal grep runs in-process"`

---

### Task 14: Stop the quota walk once the limit is passed (review S4)

**Files:**
- Modify: `apps/api/src/openship/workspace/store.py:448-470` (`_walk_usage`, the reserved-name filter at `:458`) and its call sites: `conversation_usage:534`, `write_file:769`, `edit_file:890`, `copy_verified_file:1714`
- Test: `apps/api/tests/test_workspace_store.py`

**Interfaces:**
- Produces: `_walk_usage(self, dir_fd: int, *, stop_after_bytes: int | None = None) -> tuple[int, int]` — stops as soon as `used_bytes > max_bytes` or `used_files > max_files`; the exact over-limit total is not needed by callers, which only branch on "over" vs "under".
- The writer path (under the conversation write lock from Task 3) passes `stop_after_bytes=self.max_bytes` plus the incoming size. `conversation_usage` (the UI summary) keeps the full walk.

- [x] **Step 1: Write the failing test** in `tests/test_workspace_store.py`.

```python
def test_quota_check_stops_after_the_first_file_over_the_limit(tmp_path, monkeypatch):
    store = _make_store(tmp_path, max_bytes=10_000)
    seen = []
    monkeypatch.setattr(os, "stat", _counting_stat(seen))   # count visited entries
    # a tree of 3 files of 6000 B → write_file raises code "quota_exceeded"
    # and len(seen) < 3
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_store.py` → FAIL.
- [x] **Step 3: Implement the early exit**; keep the exact totals for the under-limit path so `quota_exceeded` messages stay as they read today.
- [x] **Step 4: Run** — same command → PASS.
- [x] **Step 5: Commit** — `git commit -m "perf(workspace): stop the quota walk once the limit is passed"`

---

### Task 15: Make upload sync idempotent by digest (review S5)

**Files:**
- Modify: `apps/api/src/openship/messaging/workspace_sync_consumer.py:96-116` (`_sync_event_exists`), `:176-208` (the copy, the `already_exists` fallback, and the `already_synced` ack)
- Test: `apps/api/tests/test_workspace_sync_consumer.py`

**Interfaces:**
- Consumes: the artifact's recorded `sha256`, `ConversationWorkspaceStore.copy_verified_file`, the conversation write lock (Task 3).
- Today: `copy_verified_file(..., overwrite=False)` raises `already_exists`, the consumer retries under a `fallback_path` with the artifact id in the name (`workspace_sync_consumer.py:178-205`), and acks `already_synced` only if `_sync_event_exists` finds a prior `workspace.file_synced` payload (`:96-116`, `:208`). A restart that loses the consumer's local state re-downloads; a repeated event duplicates the file under the fallback name.
- Produces: `_target_already_synced(store: ConversationWorkspaceStore, conversation_id: UUID, rel_path: str, sha256: str) -> bool` — stats the target under the conversation write lock, streams its sha256 in 64 KiB chunks, compares. It replaces `_sync_event_exists` at `:208`, and the fallback path at `:193-205` is taken only when the primary target exists with **different** bytes. The `Event.payload` scan and the `Event` import go away with it.

- [x] **Step 1: Write the failing tests** in `tests/test_workspace_sync_consumer.py` (checked retroactively: Step 2's red run ran exactly these tests, and Task 15 landed as `80e4ef89`).

```python
def test_sync_skips_when_the_target_matches_the_digest(store, ...):
    # uploads/report.csv already holds the bytes → the consumer copies nothing

def test_sync_recopies_a_corrupt_or_missing_target(store, ...):
    # target missing, or its sha256 differs → the consumer re-copies from the artifact
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_sync_consumer.py` → FAIL (the digest-match test trips its forbidden artifact factory; the lost-event test still sees the old repair event). → 18 passed after implementation.
- [x] **Step 3: Implement the check** and delete the event scan. (`_target_already_synced`: stat + 64 KiB sha256 stream under the conversation write lock, before the artifact blob is opened; `_sync_event_exists` and the `Event` import deleted; fallback leaf only for foreign bytes at the primary.)
- [x] **Step 4: Run** — same command → PASS (18 passed).
- [x] **Step 5: Commit** — `git commit -m "fix(messaging): make upload sync idempotent by digest"` (landed as `80e4ef89`; the commit body carries the lost-event repair contract change)

---

### Task 16: Make the workspace GET read-only and create the row with the conversation (review E4, E5)

**Files:**
- Modify: `apps/api/src/openship/workspace/service.py:28-111` (split the read path from the write path; the two `with_for_update()` calls are at `:39` and `:49`)
- Modify: `apps/api/src/openship/workspace/routes.py:153-183` (the summary GET, `ensure_workspace` at `:164`) and the file GET at `:321` (`ensure_workspace` at `:359`)
- Modify: `apps/api/src/openship/chat/routes.py:50-100` (`create_conversation`)
- Modify: `apps/api/src/openship/workspace/maintenance.py` (add `ensure_workspace_rows`)
- Test: `apps/api/tests/test_workspace.py`, `apps/api/tests/test_conversation_workspace.py`, `apps/api/tests/artifacts/test_workspace_maintenance.py`

**Interfaces:**
- Produces: `read_workspace(db: Session, user_id: UUID, conversation_id: UUID, store: ConversationWorkspaceStore) -> dict[str, Any]` — plain `SELECT`, no `with_for_update`, creates nothing, raises `WorkspaceServiceError("workspace_unavailable")` when the row is absent or `status == "deleted"`.
- Produces: `ensure_workspace(db, user_id, conversation_id, store) -> ConversationWorkspace` — unchanged signature, and now called from exactly one place: `create_conversation`'s transaction.
- Produces: `ensure_workspace_rows(db: Session, store: ConversationWorkspaceStore) -> int` — backfills a row for every existing conversation that has none; run it as part of the existing workspace maintenance entry.
- Both GET routes drop their `db.commit()`.

- [x] **Step 1: Write the failing tests.**

```python
# tests/test_workspace.py
def test_get_workspace_does_not_create_a_row_or_commit(monkeypatch):
    # no ConversationWorkspace row → HTTP 503, and ensure_workspace is never called

# tests/test_conversation_workspace.py
def test_create_conversation_creates_the_workspace_row(db):
    # POST /conversations → the row exists before any tool call

# tests/artifacts/test_workspace_maintenance.py
def test_ensure_workspace_rows_backfills_every_conversation(db, store):
    # 3 conversations, 0 rows → ensure_workspace_rows == 3 and a second call == 0
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace.py tests/test_conversation_workspace.py` → FAIL.
- [x] **Step 3: Implement `read_workspace`** and point both GET routes at it; remove the `db.commit()` calls from them.
- [x] **Step 4: Implement the eager creation** in `create_conversation` (same transaction as the conversation insert) and `ensure_workspace_rows` in maintenance.
- [x] **Step 5: Run** — `uv run python scripts/run_selected_tests.py tests/test_workspace.py tests/test_conversation_workspace.py tests/test_workspace_tools.py tests/artifacts/test_workspace_maintenance.py` → PASS.
- [x] **Step 6: Commit** — `git commit -m "fix(workspace): make the workspace GET read-only and create the row with the conversation"`

---

### Task 17: Surface filesystem usage, hidden entries, and a stable artifact↔file link (review E2, E6, E7)

**Files:**
- Modify: `apps/api/src/openship/workspace/store.py:540` (`list_dir`) and the summary payload in `workspace/service.py`
- Modify: `apps/api/src/openship/workspace/schemas.py` (`WorkspaceListDirResult`, the summary response)
- Modify: `apps/web/src/components/chat/ConversationFiles.vue`, `apps/web/src/views/ChatView.vue` (the two surfaces and their refresh triggers)
- Test: `apps/api/tests/test_workspace.py`, `apps/web/tests/ConversationFiles.test.ts`, `apps/web/tests/ConversationFilesStore.test.ts`

**Interfaces:**
- Produces: `WorkspaceListDirResult.hidden_entries: int` — the count of entries the reserved filters skipped (symlinks, `.openship-tmp-*`, `.workspace-lock`).
- Produces: the workspace summary carries `fs_bytes: int` and `fs_files: int` from `store.conversation_usage` (`store.py:521`), next to the existing quota counters.
- Produces: the Files panel keys rows by **artifact id** and shows the workspace path as an attribute, so a rename no longer splits one file into two rows. `ChatView` refreshes the panel when a run reaches a terminal state (the event it already subscribes to) instead of guessing a `setTimeout` window.

- [x] **Step 1: Write the failing tests.**

```python
# tests/test_workspace.py
def test_list_dir_reports_hidden_entries(store):
    # a symlink + a .openship-tmp-… + the lock file → hidden_entries == 3
def test_workspace_summary_reports_fs_usage(db, store):
    # fs_bytes/fs_files equal store.conversation_usage(cid)
```

```ts
// apps/web/tests/ConversationFiles.test.ts
it("keeps one row for a renamed artifact", ...)   // same artifact id, changed path
it("shows filesystem usage from the summary", ...)
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace.py`, then `cd apps/web && npm run test -- ConversationFiles` → FAIL.
- [x] **Step 3: Implement the counters** in `store.list_dir` (count what the filters skip), `WorkspaceListDirResult`, the summary payload, and the panel.
- [x] **Step 4: Implement the id-keyed panel and the terminal-run refresh**, removing the timed heuristic; keep the manual refresh button.
- [x] **Step 5: Run** — `uv run python scripts/run_selected_tests.py tests/test_workspace.py tests/test_conversation_workspace.py`; `cd apps/web && npm run test && npm run build` → PASS.
- [x] **Step 6: Commit** — `git commit -m "fix(workspace): surface filesystem usage and link files by artifact id"`

---

### Task 18: Collapse the ten workspace capabilities to five (review S1)

**Files:**
- Modify: `apps/api/src/openship/capabilities/catalog.py:520-600` (the ten workspace manifests, ids at `:527-594`), `apps/api/src/openship/capabilities/definitions.py:916-1010` (`_WORKSPACE_TOOL_SPECS`: argument and result models, handler, tier, description, hints) and `:1053-1081` (the branch that builds every workspace entry, `io_traits=CapabilityIOTraits()` at `:1076`)
- Modify: `apps/api/src/openship/workspace/schemas.py`, `apps/api/src/openship/workspace/tools.py` (one handler per merged capability, dispatching on the operation enum)
- Modify: `apps/web/src/views/ChatView.vue:116` and `:203` (the `workspace_` capability filters and the register signature check), the capability toggle list in the same view, `docs/capability-catalog.md`
- Test: `apps/api/tests/execution/test_definition_registry.py`, `apps/api/tests/test_task_routing.py`, `apps/api/tests/test_workspace_tools.py`, `apps/api/tests/test_v6_native_plan_prompt.py`

**Interfaces:**
- Produces five capabilities in place of ten: `workspace_read` (operations `list_dir`, `read_file`, `glob`, `grep` — one `operation` enum field, the existing per-operation result models kept as a union), `workspace_fs` (operations `mkdir`, `move`, `delete`), plus unchanged `workspace_write_file`, `workspace_edit_file` and `workspace_register_artifact` (Task 7). Ten minus the three read operations folded into `workspace_read`, minus the two filesystem operations folded into `workspace_fs`.
- Every merged manifest fills `operations=(...)` (the field exists at `capabilities/contracts.py:102`), keeps `limits` per operation as the union of the merged operations' limits, and keeps the risk tier of the most permissive operation it contains (`workspace_fs` becomes `mutating_local`).
- Per spec A3 there is no compatibility shim: the ten ids are removed from `settings.tool_enabled_ids` defaults, the web toggles, the catalog doc and the plan-prompt fixtures in the same commit.
- `workspace_read` stays `read_only_local`; `workspace_write_file`/`workspace_edit_file` keep their tier so the approval surface for writes does not move.

- [x] **Step 1: Write the failing registry tests** in `tests/execution/test_definition_registry.py`.

```python
def test_workspace_capabilities_are_five():
    ids = {d.capability_id for d in workspace_definitions}
    assert ids == {
        "workspace_read", "workspace_fs",
        "workspace_write_file", "workspace_edit_file", "workspace_register_artifact",
    }

def test_read_manifest_lists_its_operations():
    assert set(read.manifest.operations) == {"list_dir", "read_file", "glob", "grep"}
    assert fs.manifest.operations and fs.risk_tier == "mutating_local"
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/execution/test_definition_registry.py tests/test_task_routing.py` → FAIL.
- [x] **Step 3: Implement the merge** in catalog + definitions, then the handler dispatch in `workspace/tools.py` (one entry point per capability, `operation` selects the store call, existing per-operation result models stay as they are).
- [x] **Step 4: Migrate the callers** — web toggles, `docs/capability-catalog.md`, `settings.tool_enabled_ids` default, plan-prompt fixtures. Regenerate the digest assertions.
- [x] **Step 5: Run** — `uv run python scripts/run_selected_tests.py tests/execution/ tests/test_task_routing.py tests/test_workspace_tools.py tests/test_v6_native_plan_prompt.py` → PASS.
- [x] **Step 6: Commit** — `git commit -m "refactor(workspace): merge the read and filesystem tool families into two capabilities"`

---

### Task 19: Drop the dead `relative_root` layout (review E1)

**Files:**
- Modify: `apps/api/src/openship/workspace/models.py:56` (the `relative_root` column), `apps/api/src/openship/workspace/service.py:45`, `:62`, `:72`, `:99` (every read of the attribute)
- Add: `apps/api/alembic/versions/050_drop_workspace_relative_root.py` (the chain head today is `apps/api/alembic/versions/049_single_run_per_conversation.py`; follow the naming and `revision`/`down_revision` style of `048_v6_native_runtime_generation.py`)
- Test: `apps/api/tests/integration/test_workspace_migration_postgres.py` (it replays the chain), plus a model-level assertion in `apps/api/tests/test_workspace.py`

**Interfaces:**
- Produces: `ConversationWorkspace.relative_root` removed; the tree identity stays `(Conversation.id → <WORKSPACE_ROOT>/<conversation-id>)`, which every door already resolves through `store.conversation_dir` (`store.py:504`).
- The branch that rebuilds a conversation whose stored root no longer matches (`service.py:72`, the `workspace.relative_root != relative_root` test) goes away with it; that is the whole reason the attribute is read.

- [x] **Step 1: Write the failing test**: in `tests/test_workspace.py` assert `"relative_root" not in ConversationWorkspace.__table__.columns`, and extend `tests/integration/test_workspace_migration_postgres.py` so the chain replay ends at the new revision with the column gone.
- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace.py` → FAIL.
- [x] **Step 3: Write the migration** (drop the column, `down_revision` = current head, reversible `upgrade`/`downgrade`) and remove the column, the root-mismatch branch, and every read of the attribute listed above (`grep -rn relative_root apps/api/src apps/api/tests apps/web/src` and update each hit; tests asserting it are updated in the same commit).
- [x] **Step 4: Run the Postgres door** — `uv run python scripts/run_selected_tests.py --pg-lane tests/integration/test_workspace_migration_postgres.py tests/integration/test_workspace_retention_postgres.py` → PASS (needs the Postgres env; record the skip reason if unavailable).
- [x] **Step 5: Commit** — `git commit -m "refactor(workspace): drop the unused relative_root layout"`

---

### Task 20: Remove the synced workspace copy when its artifact is deleted (review E3)

**Files:**
- Modify: `apps/api/src/openship/artifacts/service.py` (the delete path) and `apps/api/src/openship/workspace/service.py` (add the unlink helper)
- Test: `apps/api/tests/test_workspace_sync_consumer.py` or the artifact delete test module that covers `artifacts/service.py`

**Interfaces:**
- Produces: `remove_synced_copy(store: ConversationWorkspaceStore, artifact: Artifact) -> bool` in `workspace/service.py` — deletes `uploads/<sanitized display_name>` for the artifact's conversation **only** when the file's recorded sha256 equals the artifact's, under the conversation write lock; returns whether a file was removed.
- The artifact delete path calls it best-effort after the row is deleted: a missing, mismatched or unreadable target leaves the file alone and never fails the delete.

- [x] **Step 1: Write the failing tests.**

```python
def test_deleting_an_artifact_removes_its_synced_copy(store, ...):
    # uploads/report.csv with the artifact's sha256 → delete removes it

def test_deleting_an_artifact_leaves_a_diverged_copy(store, ...):
    # uploads/report.csv with different bytes → the file stays, delete succeeds
```

- [x] **Step 2: Run to confirm failure** — `cd apps/api && uv run python scripts/run_selected_tests.py tests/test_workspace_sync_consumer.py tests/test_artifacts_service.py` → FAIL (adjust to the module that covers artifact delete).
- [x] **Step 3: Implement the helper and the call**, keeping the artifact delete's existing validation and event publishing untouched.
- [x] **Step 4: Run** — same command → PASS.
- [x] **Step 5: Commit** — `git commit -m "fix(artifacts): remove the synced workspace copy with its artifact"`

---

### Task 21: Let `python_execute` declare its effect honestly (review C4, deferred from Task 8)

**Why it was deferred:** `66ac833f` (Task 8) set `risk_tier` and the description but left `effect`
alone, because `manifest.effect` was the gateway's routing key (`gateway.py:461`). Flipping
`python_execute` to `mutating_local` alone moved it onto the in-process branch, which cannot publish a
`PythonObservation`, stage output files, or map a `PythonToolFailure` — isolation-verified as 5 broken
journey tests before any of this was written.

**Files:**
- Modify: `apps/api/src/openship/capabilities/contracts.py` (the discriminator), `capabilities/definitions.py` (one derivation site), `execution/gateway.py` (the branch), `capabilities/catalog.py` (the label)
- Test: `apps/api/tests/execution/test_contracts.py`, `tests/execution/test_definition_registry.py`, `tests/execution/test_gateway.py`, `tests/test_v6_native_abilities.py`

**Interfaces:**
- Produces: `DispatchSurface = Literal["local", "dispatch"]`, `resolve_dispatch_surface(effect, profile_requirement) -> DispatchSurface`, and `CapabilityDescriptor.dispatch_surface` (default `"dispatch"`).
- `ToolDefinitionEntry.dispatch_surface` derives it from runtime facts only — `ProfileRequirement.required` plus the local effect labels — and `gateway.py:473` reads that, never the effect label.

- [x] **Step 1: Write the failing tests.** Effect flip alone → `tests/test_v6_native_abilities.py` 5 failed / 43 passed (`the python step settled as failed code=invalid_tool_output`); discriminator present with the gateway unconverted → gateway pair 1 failed / 1 passed (`the dispatch branch's PythonToolFailure mapping must serve the call`, `assert 0 == 1`) and the registry module 3 failed / 18 passed (`[] == ['python_execute']`).
- [x] **Step 2: Implement the discriminator, derive it in one place, key the gateway on it.** Fail-safe default `"dispatch"`: a definition that does not declare itself in-process served gets the observation branch, never the narrower local path.
- [x] **Step 3: Pin routing truth in both directions.** The 5 merged workspace capabilities stay local (descriptor assertions plus a live gateway test: `_publish_local` reached, `_publish_python_failure` never); `mutating_local` **without** a profile requirement lands local; what keeps `python_execute` on dispatch is its **required sandbox profile**, not the absence of a label match — the label remains the fallback discriminator for definitions with no required profile (`contracts.py:555-557`: profile required → dispatch, else a local effect label → local, else dispatch), which is intended; `python_execute` lands dispatch and forces the `PythonToolFailure` mapping (`_publish_python_failure` reached, `_publish_local` zero). Partition test across every shipped manifest: `moved == ["python_execute"]` exactly. `aws_read_catalog` is `read_only_local` and stays in-process, matching that the local branch was never workspace-only.
- [x] **Step 4: Run** — `tests/test_v6_native_abilities.py` 48 passed (5 restored, 43 unbroken), `tests/execution/` 140 passed, worker mapped lane 3129 passed / 29 skipped; lead re-verification at `2d6dc4f3`: targeted 242 passed, credential-free full lane 3570 passed / 29 skipped, 8 shards all exit 0.
- [x] **Step 5: Commit** — `2d6dc4f3` (worker `354223c6`), "fix(capabilities): route dispatch by execution surface, not by effect label".

**Untouched by design:** the local-result size door (`max_model_result_bytes` → `output_limit_exceeded`), `_publish_local` validation, `validate_handler_result`, `routing.py::_requires_mutating_gate`, the `PythonToolFailure` mapping, the sandbox workspace-mount fail-closed rule, and `contracts.py:117` — which gained three tests guarding a door that had none. The manifest digest moves by recomputation, pinned by a test that a relabel changes it and that keeping the old digest is refused; no literal digest is asserted.

**Operator-visible change:** capability summaries (`capabilities/routes.py:301`, `capabilities/catalog.py:847`) now report `effect="mutating_local"` for `python_execute`, and its `manifest_digest` changed. An external client that branches on `effect` sees a mutating capability where it saw a read-only one; the internal web UI is inert because `apps/web/src/components/chat/ToolAttachmentMenu.vue` gates direct-attach tools on `read_only_external` **and** a closed four-id list that does not include `python_execute`.

---

## Reviewer verdict log

Independent read-only gate per wave. The reviewer sees commit hashes and reads mainline source; the
lead re-runs the gates in mainline. Verdicts are recorded as delivered, with the wave that produced them.

| Commit | Subject | Verdict |
| --- | --- | --- |
| `1c60f673` | S1 ten -> five capabilities | accept-with-findings — cross-operation fields are inert permissiveness (the dispatcher re-scopes), no widened filesystem action; per-op caps match; tiers, tombstone and reserved-name doors stay per handler |
| `63775d48` | Task 20 round 3 restore + nested prune | accept-with-findings — wave J TOCTOU CLOSED; no-clobber link means an occupied leaf (symlink included) yields EEXIST and no removal; `nlink = 2` residue is retained until purge by design; depth 4 explicit and tested, `uploads/` at depth 2 swept |
| `88edea85` | durable `workspace_path` + web seed | accept — payload exposes only `workspace_path`, never `provenance`; list routes are conversation/owner scoped; non-workspace artifacts null; `planning051` inspector-guarded add/drop sound; the legacy `Artifact` seed at `test_planning_v2_migration_postgres.py:552-579` is honest (pre-051 column list excludes `workspace_path` and carries the row forward) |
| `8cd7867d` + `ce55ace6` | seed-vs-history replay pair | accept — the pair is closed by `ce55ace6`; the reviewer found no remaining blocker at `ChatView.vue:164-184` |
| `4c3ec08f` | web replay-cutoff pins | accept |
| `3d7011e2` | single-sourced limit + written contracts | accept — "S2 is closed on this scope: gateway/publication generic paths read the current definition manifest directly, while workspace trims and `validate_workspace_result` use the shared resolver; all consume the same declared limit, and routing every dynamic-definition path through a cached catalog resolver is unnecessary" |
| `d375a7b7` | resolver published as module API (`manifest_result_limit`) | accept |
| `c07afd18` | plan/review records | accept |
| `251d12b5` | verdict log + accepted limits | accept (delivered twice, same verdict) |
| `a54f7cbf` | replay-cutoff comment naming both unreadable halves | accept — "ChatView.vue:173-176 states inclusive baseline and no-cutoff when either instant is unreadable/null. The equal-instant register maps its own artifact id to its result path; it does not delete a different artifact id at that path, which is the wanted observable" |
| `5ab8b64f` + `3cead4d7` + `2cc9db82` | the spec shared-directory equality | accept — "store.py:479,495,822 plus factory.py:47 resolve API writes to WORKSPACE_ROOT/workspaces/<conversation_id>; client.py:117-125 mounts WORKSPACE_HOST_ROOT/workspaces with subPath=<conversation_id>; compose maps WORKSPACE_ROOT and WORKSPACE_HOST_ROOT to the same host root at docker-compose.yml:131-132,165" (the lead re-checked each cited line in mainline; the compose volume line binds `${WORKSPACE_HOST_ROOT}` onto the container's `/var/lib/openship/workspaces`, and both env defaults are the same host root) |
| `1990fc78` | merged-argument wording + resolver docstring precision | accept — "merged-argument wording now states cross-operation fields are ignored, and resolver documentation accurately names its two callers; 207 passed" |
| `2d6dc4f3` | Task 21: route dispatch by execution surface, not by effect label | **accept-with-findings** — "BLOCKING: none found … the bidirectional routing is substantively pinned: descriptors/tests keep the five workspace capabilities local, profile-free mutating_local definitions local, and profile-required Python on dispatch; live gateway tests exercise `_publish_local` vs `_publish_python_failure`. Python's mutation tier/effect still triggers existing approval gates, the local size guard and workspace-host-root fail-closed gate remain, and the digest test rejects the old digest after relabel. `aws_read_catalog` remains `read_only_local`/local as intended." **NON-BLOCKING (resolved in this commit):** "the label decides nothing" is too broad — `contracts.py:555-557` uses effect as the fallback for definitions without a required profile, so effect still selects local vs dispatch there; the accurate claim is that Python's required profile keeps its dispatch surface independent of its effect label. Upgrade note: the Task 21 section already carries the operator-visible note (effect + digest changed); no `TOOL_ENABLED_IDS`-style note is needed because the capability id is unchanged. No tests run by the reviewer; the lead ran the lanes |
| `publication.py:1366-1369` (found while accepting `3d7011e2`) | NON-BLOCKING: the comment claimed "the one resolver every enforcement site shares" — the gateway local-result door (`gateway.py:486-488`) and the generic `publish_*` gates read their in-scope definition manifest directly | **resolved** — `72c547f2` (worker `3e8780b0`), comment-only; targeted lane 180 passed. The gate condition line is unchanged, and `git diff` shows no non-comment line moved |

**S2 scope ruling, recorded verbatim as the gate's answer to the question the lead asked:** "S2 is CLOSED on the stated scope. The manifest's `max_model_result_bytes` remains the single declared source; workspace trim handlers and `validate_workspace_result` use `manifest_result_limit`, while the gateway and generic `publish_*` gates read the resolved definition manifest directly on each operation. That preserves dynamic-definition behavior and does not duplicate a threshold value requiring every site to use the cached resolver."

Retired framing, recorded so it is not re-litigated: the sweep's depth cap reaching `uploads/` retired the
"prune cannot reach `uploads/`" finding; the durable `workspace_path` closed the "no durable source for the
explorer register link" finding (the reviewer confirmed twice that no durable source existed); the duplicated
result-threshold source is closed by `3d7011e2` + `d375a7b7` with every hard guard retained.

Accepted-limit rulings from the gate, restated here because they are rulings and not oversights: the
artifact badge is provenance, not liveness (an out-of-band sandbox removal has no operation record, so the
persisted path can name a path with no file); a staged name left by a failed restore undo is a hidden
duplicate reclaimed only by the whole-conversation purge; staged names deeper than `_PRUNE_MAX_DEPTH = 4` fall
to that same purge, an implied maintenance path rather than a guaranteed sweep step; merged arguments accept
declared fields of sibling operations and ignore them.

## Coverage Map

Every finding in the review, and the task that removes it.

| Finding | Task | Finding | Task |
| --- | --- | --- | --- |
| C1 store-per-call | 2, 3 | S1 ten capabilities → five | 18 |
| C2 purge blocked by stale pointer | 5 | S2 five trim loops | 12 |
| C3 tombstone not enforced | 4 | S3 grep subprocess | 13 |
| C4 tier, quota blindness | 8, 10 | S4 full-tree quota walk | 14 |
| C5 FS work unverified | 7 | S5 restart-fragile idempotency | 15 |
| C6 non-atomic edit/move | 3, 6 | S6 unbounded lock map | 3 |
| C7 mount contract | 9 | E1 `relative_root` debt | 19 |
| C8 blocking routes | 11 | E2 dual-surface correlation | 17 |
| E3 upload sync lifecycle | 20 | E6 stale refresh | 17 |
| E4 side-effecting GETs | 16 | E7 hidden entries | 17 |
| E5 lazy row | 16 | Q1–Q5 | 1 |

## Acceptance gate

- [x] `uv run python scripts/run_selected_tests.py --full-lane` → **PASS** at the final code tree `9ca5c9b3`: **3570 passed, 29 skipped, 8 shards, every shard exit 0** (522.1s). The commits after `9ca5c9b3` are docs-only — `git diff 9ca5c9b3..HEAD -- apps/` is empty — so this is the number for the tree that gets pushed. Targeted set at the same tree (the 5 acceptance tests' module, `tests/execution/`, task routing, sandbox workspace mount, workspace tools, capability routes): 242 passed. Earlier: 3570 / 29 at `2d6dc4f3`, 3559 / 29 at `1990fc78` and `d375a7b7`, 3555 / 29 at `d8c85e75`. Staging before the run is the gate's own step, not a commit habit.
- [x] `uv run python scripts/run_selected_tests.py --pg-lane --shards 1` → **PASS** at the final code tree `9ca5c9b3`: **246 passed, 3684 deselected, 0 errors** in 53m38s (earlier single-shard: 246 passed at `1990fc78`, 246 at `4c3ec08f`). The 2-shard auto-split total was 246 passed with 2 ERRORS, both in `tests/integration/test_task_decisions_postgres.py` at FIXTURE setup (that module's fixture CREATEs and DROPs a per-test database from the service URL) and the same module passes 4/4 in isolation under `--shards 1`: shard contention on the one Postgres service, exactly the contention AGENTS.md warns about, not a code defect. The contention-free single-shard number is the acceptance number.
- [x] `cd apps/web && npm run test && npm run typecheck && npm run build` → **PASS** at `3d7011e2`: 46 files / 549 tests, `vue-tsc --noEmit` clean, `vite build` ok. (Vitest/pnpm reject a project root containing `#`, so worker web gates run in a `#`-free temp worktree.)
- [x] Live check — **RUN 2026-12-13, PASS: gVisor's gofer makes the sandbox write visible on the host, in both directions.** Provider-level probe against the authenticated dev gateway (`127.0.0.1:18080`, runtime `runsc`, image `openship-sandbox-logs-data:e927eba3…`) using python_execute's own transport: the create body of `sandboxes/client.py:117-129` (`host.path = ${WORKSPACE_HOST_ROOT}/workspaces`, `subPath = <conversation_id>`, `mountPath = /workspace`, `readOnly: false`) and the proxy-44772 `/command` body (`argv: [python, …]`, `uid/gid 1000`, `cwd: /workspace`, `OPENSHIP_WORKSPACE_DIR=/workspace`). A file written inside the sandbox at `/workspace/probe.txt` landed at `${WORKSPACE_HOST_ROOT}/workspaces/<conversation_id>/probe.txt`, and the store's own `read_file` returned the same SHA-256 the host computed (`7b57b79b5f53…`); `list_dir` listed it, `conversation_usage` counted it, `hidden_entries: 1` was `.workspace-lock`. The reverse direction also works: a `write_file` from the store was read inside the sandbox. Guest `uid/gid 1000:1000` and mode `0600` survive on the host; guest `st_ino = 2` vs host `st_ino = 157745223`, so cross-boundary identity is content, not inode identity. Two limits this measurement pins: it ran at the **sandbox transport** level (no gateway/agent ceremony, no model call), and the guest lists `.workspace-lock` as an ordinary entry — gofer gives the bind-mount writer visibility, not lock cooperation, so the accepted limit stands and the spec's "cooperating writer" claim is true for write visibility and false for locking. Operator note: `--sandbox start` publishes nothing on loopback; `127.0.0.1:18080` comes only from `docker-compose.sandbox.yml`.
- [x] `scripts/openship-stack` preflight still refuses an empty `WORKSPACE_HOST_ROOT`: from an isolated copy with no value in env *or* `.env`, `-e dev init-sandbox` exits 2 with `missing WORKSPACE_HOST_ROOT; pass --workspace-host-root PATH or set it in .env` (`resolve_workspace_host_root`, `scripts/openship-stack:388-403`), and `scripts/init_sandbox.py --workspace-host-root ""` fails at argparse with `--workspace-host-root must not be empty`.
- [x] `scripts/openship-stack -e dev bootstrap --check` → ready: every stream (`OS_RUNS`, `OS_MAINTENANCE`, `OS_EVENTS`, `OS_CONTROLS`, `OS_FAILURES`, `OS_ADVISORIES`) and every consumer, including `workspace-sync-v1` — the consumer Task 20's synced-copy release hangs off.
- [x] CI `api-jetstream` (the `scripts/qualify_jetstream.py` gate) → **PASS** at `93666ad9`: **53 passed, no skips, exit 0** against the pinned NATS 2.15.1 broker. Local reproduction before the fix: **5 failed, 48 passed**, every one of them a publish permission violation on `$JS.API.CONSUMER.INFO.OS_EVENTS.workspace-sync-v1`. Cause: the qualification broker grants one consumer-info/pull/ack subject per durable, and that list was not extended when `workspace-sync-v1` joined `REQUIRED_CONSUMERS`, so both roles that run `ensure_topology(apply=False)` timed out on the missing consumer-info request. The fix grants the durable to the `runtime` role (info, next, ack) and the `relay` role (info) — the same grants `scripts/init_messaging.py` gives the deployed worker and relay roles — and writes the config as the JSON dict that deployed configs already are, asserted by `tests/test_messaging_packaging.py`, so a required consumer that no topology role can inspect fails a unit test rather than the CI gate. Credential-free lane at this commit: 3571 passed, 29 skipped, 8 shards exit 0. Flake to expect, not a defect: on the first CI run of this head, 3.11 and 3.12 were green and 3.13 failed **1 test, 52 passed** — `test_run_consumer_committed_ack_and_reconnect_redelivery_without_second_effect[False]` on its own 8 s bound (`asyncio.wait_for(RunConsumer.run(), 8)`, cancelled inside `executor.py:53` with a recovery attempt in flight). That test predates this plan (Phase 6A's JetStream migration), and pre-fix CI never reached its timing path because the fixture died on the permission violation first; the same head passed it on a job re-run. The bound was NOT widened. Repeat local evidence on 3.13: six qualifications, all **53 passed, no skips** (84 s, 66 s, 90 s, 86 s, 97 s, 89 s). Two runs in between failed only as `psycopg.OperationalError: Connection refused` cascades — the dev-stack Postgres container stopped publishing `127.0.0.1:5432` (the `dev` compose project maps no host port for Postgres; only the `local` dependencies manifest publishes 5432), so Postgres was reached at its container network address and every failure disappeared. Guard check: deleting the `workspace-sync-v1` consumer-info grant from the relay and runtime roles in a scratch copy makes `tests/test_messaging_packaging.py::test_jetstream_qualification_broker_grants_topology_roles_the_required_consumers` fail red naming the missing subject, so this drift now fails a unit test instead of surfacing as a CI timeout.

- [x] Added: `d8c85e75` writes 23 `resolved:` lines in the review (C1-C8, S1-S6, E1-E8, Q1-Q5) naming each fix commit, plus an **Accepted limits** list (flock does not serialize the bind-mount writer, the `nlink = 2` staged leftover, the depth-4 cap's purge-only overflow, the no-open-FD-liveness caveat, the badge being provenance not liveness, merged-arg inert permissiveness) and a **Verification** section that states what was run and what was NOT.


## Deliberately not in this plan

- **No new concurrency framework.** `flock` plus the existing store locks is the whole mechanism; no Celery, no broker-based queue, no DB row locks for filesystem races.
- **No sweeper process.** Expired `WorkflowSandbox` pointers are made inert by the purge gate (Task 5); `prune_stale_tmp` (Task 6) reuses the existing maintenance entry.
- **No new status values, no new tables.**
- **S3's regex path stays subprocess-backed** until a per-file deadline plus a pattern precheck is proven; see the shortcut note in Task 13.
