# Review: Workspace + Artifact Filesystem refactor

status: active
type: review
date: 2026-12-11
scope: `ffc0753a..HEAD` (121 files, +14,847 / −5,149), branch `task/workspace-filesystem-storage`
reviewers: lead (principal-architect pass) + independent `architect-b` (read-only trace, model `opencode/deepseek-v4.1-flash-free`)
method: working-tree trace of execution paths; citations are `file:line` in this worktree. No code was changed, no tests, sandbox smoke test, or Postgres gate were run (review-only).
baseline: `docs/superpowers/specs/2026-12-06-workspace_filesystem_design.md` decisions A1–A4.
plan: `docs/superpowers/plans/2026-12-11-workspace_filesystem_review_remediation_plan.md` (20 tasks, this review's fix order).

Findings are grouped by severity. Every finding states the failure mechanism and the smallest change that removes it. Architect-b findings are merged; where I disproved one, that is stated.

---

## 1. Critical / blocking

### C1 — Conversation locks are decorative: the store is built per call site
- Evidence: `workspace/factory.py:29` `build_workspace_store()`; call sites `runs/worker.py:1043` (every tool context: 444, 1214, 1722), `workspace/routes.py:49` (every HTTP request), `messaging/workspace_sync_consumer.py:59` (every sync message), `workspace/registration.py:85`, `sandboxes/sessions.py:125`. Lock state is instance state: `workspace/store.py:301-312` (`self._locks_guard`, `self._conv_locks`).
- Mechanism: concurrent mutators of one conversation hold *different* `threading.RLock` objects — API process vs. worker process, request A vs. request B, sync consumer vs. tool call. Every check-then-act window is unguarded: quota walk→write (`store.py:769`), edit read-modify-write (`store.py:795-820`), sync copy, register snapshot, purge `rmtree`. The sandbox is a third writer with no lock at all (`sandboxes/client.py:117-129`). Quota overruns, half-written edits, and delete-while-writing are reachable today.
- Fix: build the store once per process (`@functools.cache` in `factory.py`) and take `fcntl.flock` on `<workspaces>/<cid>/.lock` inside `_conversation_lock`. Same API, real exclusion, no new module. (Architect-b A2 — identical.)

### C2 — Purge is permanently refused for any conversation that ever used a sandbox
- Evidence: `workspace/maintenance.py:272-285` refuses purge while `WorkflowSandbox.status in ("requested","active")`; the filter never looks at `expires_at`. The only status writes in the codebase are `sandboxes/sessions.py:286` (`active`) and `:310`/`:322` (`requested`) — there is no `expired`/`deleted` state and no sweeper.
- Mechanism: OpenSandbox recycles the sandbox at its 1800 s TTL (`sandboxes/client.py:114`), the DB pointer stays `"active"` forever, so purge answers `workspace_in_use` (409) forever. The user-facing "delete my workspace" promise is unreachable for every conversation that ran Python, and no operator path clears the row.
- Fix: add `or_(WorkflowSandbox.expires_at.is_(None), WorkflowSandbox.expires_at > now)` to the filter, and set `status="expired"` in the absence-acknowledgement path that already knows the sandbox is gone (`sessions.py:220-241`).

### C3 — Mutating workspace tools ignore the workspace tombstone, so purge races live writes
- Evidence: purge commits `workspace.status = "deleted"` (`maintenance.py:445-451`) and then unlinks artifact bytes and calls `purge_conversation_dir` (`:484-493`) after the row locks are released. `workspace/service.py:70-76` refuses `status == "deleted"`, but the tool authorization path `workspace/tools.py:105-126` only checks conversation/project archive state — never `ConversationWorkspace.status`.
- Mechanism: between the purge commit and the `rmtree` (and after it), `workspace_write_file` succeeds and re-creates `workspaces/<cid>`; the `rmtree` then deletes fresh LLM/user bytes, or leaves a directory that outlives the `"deleted"` row. Result: orphan FS bytes, quota accounting divergence, and a conversation stuck at `workspace_unavailable` (`service.py:74-76`).
- Fix: reuse the gate that already exists — join `ConversationWorkspace` in `_authorize_conversation` and refuse `status == "deleted"`, under the same `Conversation … FOR UPDATE` serialization point `service.py:33-34` documents. One query, no new machinery.

### C4 — The sandbox writes the workspace under a `read_only_local` tier
- Evidence: `capabilities/definitions.py:1245` `risk_tier="read_only_local"` for `python_execute`; the mount is read-write: `sandboxes/client.py:117-129` (`"readOnly": False`, `subPath=<cid>` → `/workspace`), `client.py:331-334` sets `cwd=/workspace` and `OPENSHIP_WORKSPACE_DIR`.
- Mechanism: the plan gate in auto mode fires only for `mutating_external` (`runs/tasks/routing.py:104-108`), so a Python step that rewrites or deletes the whole workspace is auto-approved. Sandbox writes bypass the store entirely, so `workspace_max_bytes`/`workspace_max_files` (`store.py:769`) never see them — a Python step can exhaust quota and the next `workspace_write_file` fails `quota_exceeded`. No `workspace.*` event is emitted, so the tree refresh (`apps/web/src/views/ChatView.vue:184-207`) and any FS audit trail miss every sandbox mutation.
- Fix: pick one authority for the mounted case. Minimal coherent change: resolve the tier as `mutating_local` when `requirements.workspace_conversation_id` is set, and run one quota `verify` after the Python step so overruns surface as an error instead of silent drift.

### C5 — Workspace work can never satisfy a plan deliverable
- Evidence: workspace manifests declare `outputs: ()` (`capabilities/catalog.py:613`) and `io_traits=CapabilityIOTraits()` (`capabilities/definitions.py:1076`) → `max_output_aliases=0` (`capabilities/contracts.py:515`), enforced at plan time (`runs/tasks/inference.py:1596-1611`). Deliverable coverage only counts `progress.verified_outputs` (`runs/tasks/verification.py:412-421`), populated from `operation.output_artifact_ids` (`runs/tasks/state.py:1795-1832`). The workspace publication hook validates JSON and size only and never sets that field (`execution/publication.py:1321-1346`).
- Mechanism: every workspace step is `is_result_only` (`runs/tasks/contracts.py:146`) and passes verification on the stored tool result digest. "Produce report.csv" is marked verified while the only copy is a mutable file that a later step, purge, or sandbox run can delete. `workspace_register_artifact` does create a ready artifact bound to its operation (`workspace/registration.py:361-374`), but it is not in `output_artifact_ids`, so it never covers a deliverable.
- Fix (3 small edits, reusing machinery `python_execute` already uses at `catalog.py:648-652`): declare `outputs=(OutputPolicy(name="workspace-file", mutability="immutable"),)` for `workspace_register_artifact`, set `io_traits=CapabilityIOTraits(produces_artifact=True, max_output_aliases=1)` in `definitions.py:1076`, and append the registered artifact id to `operation.output_artifact_ids` in the workspace publication hook. (Architect-b A5 — same finding, mechanism confirmed.)

### C6 — Validate-then-act races against a second writer
- Evidence: quota walk before write (`store.py:769`), `edit_file` full-file RMW (`store.py:795-820`), `move(overwrite=True)` rename clobbers a target that the sandbox may have just written, with no expected-digest check (`store.py:1490-1538`), sandbox bind mount as an uncoordinated writer (`sandboxes/client.py:117-129`).
- Mechanism: TOCTOU between validation and the rename/write, with a writer the codebase explicitly provisions and never excludes.
- Fix: C1's flock closes every API-side window. For the sandbox writer, state the invariant in the tool description and add an `expected_sha256` target check to `move` (the parameter already exists for `edit_file`). Do not add a new concurrency framework.

### C7 — Silent loss of the workspace when `WORKSPACE_HOST_ROOT` is unset (corrected form of architect-b A1)
- Evidence: the mount is skipped when the host root is empty (`sandboxes/client.py:117-118`); `sandboxes/tool.py:197-202` returns `None` for the workspace conversation id in the same case, so `client.py:331-334` does **not** set `cwd`/`OPENSHIP_WORKSPACE_DIR`. Deploy preflight is fail-closed (`scripts/init_sandbox.py:141-150` pins `allowed_host_paths`; `scripts/openship-stack:389-404` refuses a missing host root), but `docker-compose.prod.yml:24` defaults it to empty and the API has no runtime gate.
- Mechanism: an operator who starts API + OpenSandbox without `init-sandbox` gets Python steps that silently run with no `/workspace` and no workspace files. The model sees `path_not_found`/missing env vars; the operator sees a working system.
- Fix: fail closed in `sandboxes/tool.py:180-188` — raise `SandboxUnavailable` when a workspace-bound create is requested with an empty `settings.workspace_host_root`, and mirror the check in the API startup preflight.
- Correction: architect-b's A1 claims `cwd=/workspace` is forced unconditionally with no mount. It is not: the host-root gate at `tool.py:197-202` prevents it. The real gap is the missing fail-closed config gate, not container-layer writes.

### C8 — Blocking filesystem I/O on the API event loop
- Evidence: the tree route correctly offloads (`workspace/routes.py:492-501`), the file-slice route calls `store.read_file` inline (`:525`) and the download route streams blocking reads. `store.read_file` reads the whole file (≤16 MB) and hashes it to return a 200-line window (`store.py:649-733`).
- Mechanism: one large file read stalls every other request served by that API worker; the repo's own comment at `routes.py:492-494` states the convention.
- Fix: `await asyncio.to_thread(store.read_file, …)` (2 lines) and stream only the requested window instead of hashing the whole file. (Architect-b A6 — same finding.)

---

## 2. Simplification opportunities

### S1 — 10 capabilities, 10 wrappers, 10 toggles for one filesystem
`catalog.py:525-600` (10 manifests, 10 digests), `definitions.py:920-1010` (10 spec rows), `apps/web/src/components/settings/GlobalSettings.vue:13-26` and `:78-87` (groups + labels), plus prompt surface for each. Replacement: `workspace_read` (`op`: list|read|glob|grep, `read_only_local`) and `workspace_fs` (`op`: mkdir|delete|move, `mutating_local`); keep `write_file`, `edit_file`, `register_artifact` separate — their CAS and artifact semantics are genuinely different. 10 → 6 with no behavior loss. (Architect-b B1 proposed 1 capability; the split keeps the risk tiers meaningful, which is the reason the manifests exist.)

### S2 — The 16 KiB result trim exists six times
Five trim loops in `workspace/tools.py` (list/read/glob/grep/edit) plus `execution/gateway.py:474` and `execution/publication.py:1334` re-hardcode the constant. Replacement: one `trim_to_limit(result, manifest.limits["max_model_result_bytes"])` helper fed by the manifest limit that already reaches the gateway. (Architect-b B2 — same.)

### S3 — `grep` reads every candidate file before matching, and spawns an interpreter
`store.py:1235-1317` reads whole candidate files (≤16 MB each) into memory, matches after reading, and never exits early at `max_matches`; regex mode shells out to `sys.executable -S -c` in 256-file/2 MB JSON batches (`store.py:1319-1386`). Replacement: in-process `re` over 64 KiB line-chunked reads with the existing deadline and early exit at `max_matches`. Deletes the subprocess protocol, the JSON batching, the interpreter-spawn failure surface, and ~150 lines.

### S4 — Quota is recomputed by walking the whole tree on every write
`store.py:769` (also 890, 1714). The artifact side already models the cheaper design: `ArtifactQuota` counters updated in place (`artifacts/service.py:225-279`). Replacement: per-conversation counters + a `verify`/repair command that recomputes on demand. Removes O(tree) work from the write hot path. (Architect-b B3 — same.)

### S5 — Sync idempotency scans the events table with `LIKE '%uuid%'`
`messaging/workspace_sync_consumer.py:96-116`. Replacement: the consumer already computes the digest and the target path `uploads/<name>` — "target exists with this sha256" is the idempotency key. Drop the event scan. (Architect-b B5 — same.)

### S6 — Unbounded lock map
`store.py:302` never evicts; with C1's process-wide store it becomes a permanent per-conversation entry in a long-lived worker. Replacement: `WeakValueDictionary`, or reuse the cursor LRU that already exists. (Architect-b B4 — same.)

---

## 3. Extensibility and alignment

### E1 — A column that no longer describes where the bytes are
`ConversationWorkspace.relative_root` is still `projects/<pid>/conversations/<cid>` (`workspace/service.py:45`) while workspace bytes live at `<workspace_root>/workspaces/<cid>` (unified anchor `<workspace_root>/.storage-id`, `config.py:114-119,134`). Anyone reading the column gets the wrong path. Fix: store `workspaces/<cid>`, or drop the column in the next migration.

### E2 — Two surfaces correlated by basename
Artifact list + FS tree are two tabs (`ConversationFiles.vue:65-80`) with dual endpoints. `isRegisteredArtifact` marks a workspace file as registered when *any* ready artifact shares its basename (`:95-97`) — false positives for same-named files. Fix: `register_workspace_file_as_artifact` already knows the path (`registration.py:330`, emitted in the `artifact.created` payload); persist path+artifact id and correlate by id.

### E3 — Uploads sync one way and never clean up
`workspace_sync_consumer.py` copies artifact bytes to `uploads/<name>`; deleting the artifact leaves the workspace copy, and the UI papers over it (`ConversationFiles.vue:91-93`). Fix: record the sync target on the artifact and unlink it through the store in the same purge walk that already enumerates the conversation's artifacts (`maintenance.py:389-419`).

### E4 — GET routes mutate
`routes.py:164` and `:360` call `ensure_workspace` and commit inside GET handlers. Reads are not idempotent, proxy prefetch/retry create rows, and no response is cacheable. Fix: make GETs read-only (`workspace_unavailable` when the row is absent) and create the row when the conversation is created.

### E5 — `conversation_workspace` is gated on a lazily-created row
`catalog.py:611` requires `conversation_workspace`; the row is created by a GET (E4), so a conversation whose UI was never opened reports `workspace_unavailable` for every workspace tool until a page load lands. Fix: create at conversation creation — same change as E4.

### E6 — Three path vocabularies for the model
`/workspace` (sandbox, `client.py:331-334`), relative paths (workspace tools), artifact ids (artifact tools). The round trip today: `workspace_register_artifact` → artifact id → `python_execute(input_ids=…)` → read `OPENSHIP_INPUT_DIR` → write `OPENSHIP_OUTPUT_DIR` → register again. Fix: state that loop in the `python_execute` prompt hints (`definitions.py:1226-1244`) and declare precedence between `OPENSHIP_OUTPUT_DIR` and `/workspace`; keep the mechanics (the immutable-artifact boundary is the point).

### E7 — Symlinks and reserved names are invisible to the model's own accounting
list/glob/quota skip symlinks; `.openship-tmp-*` (`workspace/posix.py:_TMP_PREFIX`) is counted by the quota walk but never listed, so a crashed write consumes quota the model cannot see or free. Fix: surface a `hidden_entries` count in list output and report the quota basis.

### E8 — Deploy defaults disagree with the runtime defaults
`docker-compose.prod.yml:24` (`WORKSPACE_HOST_ROOT: ${WORKSPACE_HOST_ROOT:-}`) and `:136`/`:182` (`${WORKSPACE_HOST_ROOT:-./.openship/workspaces}`) fall back to a compose-relative path that the sandbox provider on the host cannot see, while `scripts/openship-stack:406-417` canonicalizes that same fallback. Fix: make the empty case explicit — refuse to start the sandbox profile when the mount identity is absent (C7), rather than defaulting to a path only one process can resolve.

---

## 4. Open questions (unanswered by the spec)

1. **Who is the authority for workspace mutation?** Worker-side store tools, the sandbox bind mount (`client.py:127`), and the API explorer (spec A4, `:ro`) all touch the same tree. The answer decides whether C1's flock is sufficient or the mount must become read-only.
2. **What is the concurrency model?** `runs/worker.py:1010-1030` (lease + fence) implies multiple workers, and the API is a separate process, yet no doc states the expected process count. Flock vs. DB row locks depends on it.
3. **Is a workspace optional per conversation?** Tools gate on `conversation_workspace`, the row is lazy, purge is user-facing. What is the lifecycle of a conversation that never uses it?
4. **What counts as FS deliverable evidence?** Registered artifact, a path+sha256 evidence ref in the tool result, or sandbox output artifacts only. C5's fix shape depends on the answer.
5. **Who owns filesystem garbage collection?** Events expire (`config.py:196`), sandboxes expire (`client.py:114`), and no code sweeps `WorkflowSandbox` rows (C2) or `.openship-tmp-*` files. Which component is the janitor, and where is it scheduled?

---

## 5. Verified as correct (no action)

- Register idempotency key `{operation_id}:ws-tool` (`tools.py:540`) is valid for `analysis_output` and gives per-operation replay safety (`artifacts/service.py:182-223`); it cannot collide across operations.
- `apps/web/src/components/settings/GlobalSettings.vue:13-87` is consistent; the previously suspected stale `workspace_search_files` id does not exist in the tree.
- `scripts/init_sandbox.py:130-169` renders exactly one allowed host path and fails preflight on any broader config.
- OpenSandbox host-volume `subPath` semantics were checked against upstream docs (host-volume-mount example, OSEP-0003): the sandbox sees only `<host_root>/workspaces/<cid>`, so per-conversation isolation is the provider's behavior, not an assumption.
- `sessions.py:140-294` (create intent, probe, absence acknowledgement, `SandboxCreationUncertain` window at `:80-90`) is the strongest part of the refactor; the 60 s create timeout (`client.py:136`) matches the measured cold-create cost.
- No frontend chunked SHA-256 problem exists (architect-b D5, confirmed a non-issue).

## 6. Fix order

1. C1 + C6 (one store per process + flock) — unblocks every other correctness claim.
2. C2 + C3 (expiry-aware purge gate; tool-level tombstone check) — user-facing data safety.
3. C5 (register as an output producer) — makes workspace work verifiable.
4. C4 + C7 (tier for mounted Python; fail-closed host root) — closes the gate/audit hole.
5. C8, then S2, S3, S4, S5, S6, S1 — cost and maintenance reductions, each independently shippable.
6. E1–E8 as one cleanup pass, plus answers to Q1–Q5 written into the spec.

---

## 7. Not verified

Review-only: no test lane (`scripts/run_selected_tests.py`), no Postgres gate, no live OpenSandbox create/mount smoke test, no gVisor bind-mount caching behavior check. `gVisor` is configured at `deploy/sandbox/config.example.toml:16-19`; cross-container write visibility/caching through the runsc gofer was not exercised.

---

## 8. Resolution

One line per finding: the fix commit on `task/workspace-filesystem-storage`. Plan rows carry the test
evidence; the plan is
`docs/superpowers/plans/2026-12-11-workspace_filesystem_review_remediation_plan.md`.

- resolved: C1 — `9d41f843` (one store per process) + `6f4a1a74` (cross-process conversation flock on the reserved `.workspace-lock`, bounded lock map)
- resolved: C2 — `c65cde43` (expiry-aware purge gate, `expired` status on the absence path)
- resolved: C3 — `77d3eb19` (workspace tombstone enforced on every workspace tool door)
- resolved: C4 — `66ac833f` (python_execute tier `mutating_local`) + `7931e466` (quota-overrun visibility in `validate_workspace_result`). The manifest `effect="mutating_local"` half is resolved by plan Task 21, `2d6dc4f3`: the gateway no longer routes on the effect label, it routes on `dispatch_surface` (derived from the sandbox profile requirement, fail-safe default `dispatch`), so python_execute states its effect honestly and keeps the branch that publishes `PythonObservation`, stages output files, and maps `PythonToolFailure`
- resolved: C5 — `0aa45a9c` (`workspace_register_artifact` declares the output alias / deliverable)
- resolved: C6 — `a4d58264` (move CAS destination digest + stale-tmp sweep) + `60069a2f` + `9ce5eeb2` + `63775d48` (synced-copy release: hash -> atomic rename to a reserved staging name -> verify `(st_dev, st_ino)` + digest on the staged fd -> unlink the staged inode; no-clobber `os.link` undo; nested age-bounded sweep)
- resolved: C7 — `f8cf9235` (fail-closed when `WORKSPACE_HOST_ROOT` is unset)
- resolved: C8 — `0a96f41b` (workspace reads streamed off the event loop)
- resolved: S1 — `1c60f673` (ten capabilities -> five, no compatibility shim)
- resolved: S2 — `164d9eb8` (one `_fit_under_limit` helper, limit read from the capability manifest)
- resolved: S3 — `559ecf00` + `2368084f` (in-process literal grep, whole-file classification before reporting, deadline enforced per read chunk)
- resolved: S4 — `fd4d2189` (quota walk stops once the running total passes the limit)
- resolved: S5 — `80e4ef89` (sync idempotency keyed on the target digest, no `LIKE '%uuid%'` scan)
- resolved: S6 — `6f4a1a74` (lock map is a `WeakValueDictionary`)
- resolved: E1 — `8a52f14f` (alembic `planning050` drops the dead `relative_root` column)
- resolved: E2 — `50e9f77f` + `4e7b1488` + `8cd7867d` + `88edea85` + `ce55ace6` (surfaces correlate by artifact id on exact paths, never by basename)
- resolved: E3 — `60069a2f` + `9ce5eeb2` + `63775d48` (the synced workspace copy is removed when its artifact is deleted, both candidate leaves)
- resolved: E4 — `b4e0a960` (GET routes no longer mutate)
- resolved: E5 — `b4e0a960` (row created with the conversation + `ensure_workspace_rows` backfill)
- resolved: E6 — `50e9f77f` (one path vocabulary on the tool surface)
- resolved: E7 — `50e9f77f` + `164d9eb8` (hidden entries counted and passed through to the model's own accounting)
- resolved: E8 — `f8cf9235` (deploy defaults match the runtime defaults)
- resolved: Q1-Q5 — `ee9027c2` (answers recorded in the spec)

### Accepted limits (resolved code, stated boundaries)

- `remove_synced_copy` serializes store/API writers with the conversation flock; the sandbox's bind-mount
  writer never takes it, which is why the door is a move-verify-unlink and its undo is a no-clobber link.
  If the undo's link succeeds and its staged-name unlink fails, the staged name stays at `nlink = 2` and the
  sweep's `st_nlink == 1` guard skips it: a hidden duplicate (quota + hidden-entry cost) reclaimed only by
  the whole-conversation purge.
- `prune_stale_tmp` walks to `_PRUNE_MAX_DEPTH = 4`. Staged names deeper than the cap fall to the
  whole-conversation purge, which is an implied maintenance path, not a guaranteed sweep step.
- The sweep has no open-FD liveness test, so a direct sandbox writer holding a single-link
  `.openship-tmp-*` entry open past the age bound would have it unlinked — a reserved-namespace property of
  a manual sweep that is not wired to a scheduler today.
- The Files panel's artifact badge is provenance, not liveness: an out-of-band sandbox removal (no
  operation record) leaves the artifact row's `workspace_path` pointing at a path with no file. The
  reviewer's upgrade path is a liveness check against the tree/list-dir read, not a new persisted field.
- Merged capability arguments accept fields belonging to sibling operations of the same capability and
  ignore them (inert permissiveness, no widened scope); a field from the other capability is rejected.
- The web artifact-file map replays operations scoped to each mapping's own baseline, so a pre-registration
  delete/move cannot erase a newer registration. Timestamps compare as `(epoch seconds, microsecond
  fraction)`; an unparseable timestamp means "no cutoff", the pre-fix behavior.

## 9. Verification (added at remediation; section 7 was accurate when written)

- Credential-free full lane: **3559 passed, 29 skipped, 8 shards, every shard exit 0** at the tip `1990fc78` (an earlier run at `d8c85e75` was 3555; the plan's Acceptance gate carries each lane's hash).
- Postgres lane (`-m "postgres and not jetstream"`, chain head `planning051`): **246 passed, 0 errors** run single-shard. The 2-shard auto-split total was 246 passed with 2 ERRORS, both at FIXTURE setup in `tests/integration/test_task_decisions_postgres.py` (its fixture CREATEs/DROPs a per-test database from the service URL); the same module passes 4/4 under `--shards 1`, so those are shard contention on the one Postgres service, not a defect. The contention-free number is the one to cite.
- Merged `workspace_fs` result-shape disjointness is pinned in `apps/web/tests/ChatView.test.ts`, and the dispatch site carries the invariant: shape-reading a `workspace_fs` result requires the `operation` discriminator. Merged-argument inert permissiveness is written into `workspace/schemas.py` and both dispatchers, with a behavior pin. `validate_workspace_result` no longer re-hardcodes 16 KiB: it reads the capability manifest through `workspace/tools.py::manifest_result_limit` (public module API since `d375a7b7`), and the threshold test moves the declared limit in both directions.
- Web: 549 tests across 46 files, `vue-tsc` clean, `vite build` ok (tip `a54f7cbf` and later; no executable web change since).
- Preflight: `scripts/openship-stack -e dev bootstrap --check` reports every stream and consumer ready
  (including `workspace-sync-v1`); an empty `WORKSPACE_HOST_ROOT` is refused by `scripts/openship-stack`
  and by `scripts/init_sandbox.py`.
- **Live gVisor gofer write-visibility check: RUN, and it PASSES in both directions** (2026-12-13,
  provider-level probe against the authenticated dev gateway on `127.0.0.1:18080`, runtime `runsc`,
  image `openship-sandbox-logs-data:e927eba3…`). The probe used python_execute's own transport — the
  same create body as `sandboxes/client.py:117-129` (`host.path = ${WORKSPACE_HOST_ROOT}/workspaces`,
  `subPath = <conversation_id>`, `mountPath = /workspace`, `readOnly: false`) and the same proxy-44772
  `/command` shape (`argv: [python, …]`, `uid/gid 1000`, `cwd: /workspace`,
  `envs.OPENSHIP_WORKSPACE_DIR = /workspace`). It did **not** run through the gateway/agent journey: no
  model call, no DB run, so the gateway's own publish/validation ceremony is untested by this probe.
  - Sandbox -> host: a file written inside the sandbox at `/workspace/probe.txt` appeared on the host at
    `${WORKSPACE_HOST_ROOT}/workspaces/<conversation_id>/probe.txt` with the same content, and the store's
    own `read_file` returned the same SHA-256 (`7b57b79b5f53…`) the host computed. `list_dir` listed it,
    `conversation_usage` counted it, and `hidden_entries: 1` was the `.workspace-lock` — the store's
    accounting treats a sandbox-written file exactly like a store-written one. Guest `uid/gid 1000:1000`
    and mode `0600` are preserved on the host.
  - Host -> sandbox: a file written through `ConversationWorkspaceStore.write_file` before the sandbox
    started was read back inside the sandbox at `/workspace/host_marker.txt`.
  - `st_ino` differs by design: the guest saw inode `2`, the host saw `157745223`. The gofer presents a
    distinct guest inode for the same host file, so cross-boundary identity is **content**, not inode
    identity. No write-visibility lag was observed in this run.
  - What this does NOT buy: the guest lists `.workspace-lock` as an ordinary entry, so the sandbox writer
    can see and remove the lock **name**; gofer gives visibility, not lock cooperation. The accepted limit
    that the flock does not serialize the bind-mount writer stands, and is now measured rather than
    assumed. The spec's "cooperating writer" claim is therefore true for **write visibility** and false
    for **locking**: the bind-mount writer is a visible writer, not a lock-respecting one.
  - Operator note: `-e dev --sandbox start` publishes nothing on loopback. The authenticated gateway on
    `127.0.0.1:18080` comes only from `docker-compose.sandbox.yml`, so a host-client probe needs that
    file added when recreating the gateway.
