# Workspace Filesystem Storage — Architecture Design & High-Level Plan

> **Authors:** `@architect` (Design & Component Plan) & `@advisor` (Independent System Validation)  
> **Coordinator:** `@coordinator`

---

## 1. Validated Current-State Findings

1. **Current "workspace" is an immutable snapshot artifact store, not DB blobs or a mutable tree:**
   - `ConversationWorkspace` (`conversation_workspaces`) binds `(conversation_id, project_id)` to a `relative_root` inside `LocalArtifactStore` (`ARTIFACT_ROOT=/var/lib/openship/artifacts`, shared Docker volume `artifactdata` mounted in `api` and `worker`).
   - Workspace files are immutable `Artifact` rows in Postgres backed by content blobs verified with `dir_fd` + `O_NOFOLLOW`, `st_nlink == 1`, and SHA-256.
   - Only `workspace_list_files` and `workspace_read_file` exist (addressing immutable `artifact_id` UUIDs with a 16 KiB payload cap).
2. **Critical immutable-artifact couplings that must NOT be broken:**
   - `python_source_versions` holds a composite `FOREIGN KEY (artifact_id, sha256, size_bytes, media_type) REFERENCES artifacts ON DELETE RESTRICT`.
   - `TaskInputBinding`, `TaskStepAttempt.diagnostic_artifact_id`, `validate_workspace_result`, and `ConversationFiles.vue` (chunked SHA-256 verification) depend on immutable `Artifact` snapshots.
3. **Sandboxes are already 1:1 per conversation, with no volume mounts yet:**
   - `WorkflowSandbox` (`workflow_sandboxes`) is `UNIQUE (project_id, conversation_id)` with a 1800s TTL.
   - `OpenSandboxClient.create()` sends `POST /v1/sandboxes` without `volumes`. Files are currently HTTP-uploaded/downloaded via `execd` proxy (`/files/upload`, 4 MB/file, 8 MB total).
   - `opensandbox/server` (`release-1.2.0`) supports `[storage] allowed_host_paths` in `config.toml` and `volumes` (`host.path` + `subPath` + `mountPath`) in `POST /v1/sandboxes` — though bind mounts under `docker_runtime = "runsc"` (gVisor) and rootless Podman are untested on this stack and require a 1-command pre-implementation smoke test.
   - `deploy/sandbox/images.json` already includes `devops-shell` (`Bash 5.2.37`, `Git 2.47.3`), and both `api`/`worker` and sandbox workloads run as **UID/GID `1000:1000`**.
4. **Capability & v6 Planning constraints:**
   - `CapabilityManifest.effect` currently restricts effects to `Literal["read_only_external", "read_only_local"]` (`mutating_local` cannot be registered without extending `effect`).
   - `runs/tasks/routing.py` (`_is_mutating_tier`) and `runs/nodes/planning.py` treat **any** `risk_tier` starting with `mutating_` (including `mutating_local`) as `expanded_scope`, forcing `plan_confirmation` human approval gates on `for_each` steps and repair revisions.
   - `capabilities/policy.py` defaults newly installed capabilities to enabled; `GlobalSettings.vue` renders per-capability toggles (and currently has a stale `workspace_search_files` label).

---

## 2. Target Architecture Design

### A. Keying, Layout & Coexistence
- **Key by `conversation_id` (not `run_id`):** Conversations span multiple sequential turns/runs, OpenShip already serializes active runs per conversation (`ACTIVE_RUN_STATUSES` + `Conversation` `FOR UPDATE`), and `WorkflowSandbox` is already 1:1 per `(project_id, conversation_id)`. Files and `.git` state persist across turns and sandbox recycles.
- **Directory layout:** `<WORKSPACE_ROOT>/workspaces/<conversation_id>/` — the store's default `subdir="workspaces"` puts every conversation one segment below the root (section B), so the root itself never holds conversation directories. Canonical lowercase UUIDv4, single path segment. Postgres `conversations` remains the authoritative `(user_id, project_id, conversation_id)` ownership index.
- **Strict separation from `ARTIFACT_ROOT`:** Keep `ARTIFACT_ROOT` immutable for attachments, chart outputs, Python source lineage, and `TaskInputBinding` provenance. `WORKSPACE_ROOT` holds the mutable per-conversation working tree, with an optional import/export bridge between artifacts and workspace files.

### B. Host, Container & Sandbox Mount Model
- **Configuration:**
  - `WORKSPACE_HOST_ROOT`: configurable absolute host directory (e.g. `${OPENSHIP_WORKSPACE_HOST_ROOT:-./.openship/workspaces}`).
  - `WORKSPACE_ROOT`: container mount point (default `/var/lib/openship/workspaces`).
- **Mounts:**
  - `worker`: `${WORKSPACE_HOST_ROOT}:/var/lib/openship/workspaces:rw` (creates `workspaces/<conversation_id>/` lazily with mode `0700`, UID/GID `1000:1000`).
  - `api`: `${WORKSPACE_HOST_ROOT}:/var/lib/openship/workspaces:ro` (Phase 1 read-only explorer/preview; `:rw` only if browser-side workspace writes are desired).
  - `opensandbox-server`: does not mount workspaces itself; `config.toml` requires non-empty `[storage] allowed_host_paths = ["<ABSOLUTE_WORKSPACE_HOST_ROOT>"]` (fail-closed in stack init/preflight if empty).
  - **Per-sandbox mount:** The store's default `subdir="workspaces"` places each conversation at `<WORKSPACE_ROOT>/workspaces/<conversation_id>`, and the worker ensures that directory exists, then `OpenSandboxClient.create()` mounts **only that conversation's directory** to `/workspace` (`subPath: "<conversation_id>"`, `mountPath: "/workspace"`, `readOnly: false`) because the client joins `workspaces` onto `WORKSPACE_HOST_ROOT`. The directory the API writes and the directory the sandbox mounts are BOTH `${WORKSPACE_HOST_ROOT}/workspaces/<conversation_id>`. `RuntimeRequirements.key` includes workspace mount state so an unmounted sandbox is never reused for a workspace-mounted run.
- **Shared-directory rule (silent failure):** The API store and the sandbox mount are two views of one host directory: the store writes `<WORKSPACE_ROOT>/workspaces/<conversation_id>` (default `subdir="workspaces"`, which `build_workspace_store` never overrides), surfaced on the host as `${WORKSPACE_HOST_ROOT}/workspaces/<conversation_id>`, and `OpenSandboxClient` mounts `${WORKSPACE_HOST_ROOT}/workspaces` with `subPath=<conversation_id>`. If `WORKSPACE_HOST_ROOT` is set one level off (e.g. the anchor parent `.openship` instead of `.openship/workspaces`), the two views diverge silently — the sandbox sees an empty `/workspace`, API writes land in a tree no sandbox touches, and nothing raises. Self-check: under the container mount mapping, the host directory the API writes into (the compose bind source plus `/workspaces`) must equal the host directory the sandbox mounts from (`WORKSPACE_HOST_ROOT` plus `/workspaces`).
- **UID / Rootless Podman note:** In rootful Docker, `1000:1000` aligns across `api`, `worker`, and sandbox. In rootless Podman (`opensandbox-server` runs as `0:0` with `label=disable`), host provisioning must ensure container UID `1000:1000` has RW ownership in the rootless userns and compatible SELinux labeling.

### C. `workspace_*` Tool Surface & Hybrid Execution
- **Hybrid execution:**
  - File/search tools run in the **worker** using pure Python stdlib (zero external dependencies): works even when `SANDBOX_ENABLED=false`, avoids sandbox cold-start/HTTP latency, enforces `O_NOFOLLOW` descriptor-relative security, and keeps payloads within the 16 KiB tool-result limit.
  - Code, `git`, builds, and test runners execute inside **OpenSandbox** (`devops-shell` / Python profiles) with `/workspace` (`OPENSHIP_WORKSPACE_DIR`) mounted RW.
- **Proposed new path-based capabilities** (distinct IDs so legacy `workspace_list_files` / `workspace_read_file` stay intact for `TaskInputBinding`):
  - Read-only (`effect="read_only_local"`, `risk_tier="read_only_local"`):
    - `workspace_list`: directory listing (`path`, `depth`, `limit`, `cursor`) with kind (`file|dir|symlink`), size, mtime.
    - `workspace_read`: line-range read (`path`, `start_line`, `end_line`/`max_lines`, `max_bytes`) returning numbered lines, total lines, truncation info, and `sha256`; refuses binary files safely.
    - `workspace_glob`: bounded path pattern search (`pattern`, `base_path`, `max_results`).
    - `workspace_grep`: bounded content search (`pattern`, `fixed_string=True` default, `path`/`glob`, `context_lines`, `case_sensitive`, `max_matches`, hard file/byte/time limits, and ReDoS protection for regex mode).
  - Mutating (`effect="mutating_local"`, `risk_tier="mutating_local"`):
    - `workspace_mkdir`: idempotent directory creation (`path`, `parents=True`).
    - `workspace_write`: atomic create/overwrite (`path`, `content`, `create_parents`, optional `expected_sha256` optimistic guard).
    - `workspace_edit`: surgical edit via unique `old_text`/`new_text` (or line-range replacement), failing closed on missing/ambiguous targets; returns bounded unified diff + new `sha256`.
    - `workspace_delete` / `workspace_move`: remove file/dir or rename within workspace (refusing workspace root itself).

### D. Security Boundary (Defense in Depth)
1. **Server-derived scoping:** Workspace path always derives from verified `context.authorization.conversation_id` + DB ownership check; model inputs never supply root paths or conversation IDs.
2. **Symlink & TOCTOU defense on worker/API:** Because a sandbox with RW `/workspace` could create `ln -s /run/secrets/openship-sandbox-key /workspace/leak.txt` or swap a directory mid-operation, **every** workspace tool and HTTP endpoint must walk every segment via POSIX `dir_fd` (`O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`), open leaves with `O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`, verify `stat.S_ISREG`, reject symlinks/FIFOs/devices, and write via `O_CREAT | O_EXCL | O_NOFOLLOW` temp files + `os.replace()`.
3. **Sandbox isolation:** Only `<WORKSPACE_HOST_ROOT>/workspaces/<conversation_id>` is mounted at `/workspace`; sibling conversations, `ARTIFACT_ROOT`, and secrets are absent from the sandbox mount namespace.
4. **Concurrency & DoS caps:** Per-conversation worker write lock + atomic writes + optional `expected_sha256` protect against `tool_concurrency > 1` or concurrent `api` reads. Soft quotas (`WORKSPACE_MAX_BYTES`, `WORKSPACE_MAX_FILES`, `WORKSPACE_MAX_FILE_BYTES`) and pre-sandbox disk checks bound disk usage; hard scan/time caps protect `glob`/`grep`.

---

## 3. High-Level Component Implementation Plan

1. **Configuration & Deployment Topology** — Add workspace root and limit settings; bind-mount host workspace root into `worker` (`rw`) and `api` (`ro`); configure fail-closed `[storage] allowed_host_paths` in OpenSandbox stack scripts/templates.
2. **Filesystem Workspace Store** — Build a zero-dependency POSIX `ConversationWorkspaceStore` implementing `dir_fd`/`O_NOFOLLOW` traversal, strict path/UUID validation, regular-file checks, atomic writes, bounded line-range reading, bounded glob/grep with ReDoS safety, soft quota accounting, and safe recursive purge.
3. **Workspace Metadata & Lifecycle Service** — Extend workspace lifecycle and maintenance to provision/verify conversation directories, enforce read-only archival checks, and block purge while active runs or sandboxes exist.
4. **Capability System & Tool Gateway** — Extend `CapabilityManifest.effect` and `ToolGateway` local dispatch/publication to support `mutating_local`; configure v6 planning/approval policy for conversation-local workspace mutations; register the new `workspace_*` capabilities while keeping legacy artifact-read capabilities intact.
5. **Workspace Tool Handlers** — Implement the bounded `workspace_*` tools delegating to `ConversationWorkspaceStore` with 16 KiB response caps and a closed error vocabulary.
6. **OpenSandbox Volume & Execution Integration** — Validate `volumes` + `subPath` under `runsc`/rootless Podman via a pre-implementation smoke check; update `RuntimeRequirements` (including cache key), `OpenSandboxClient`, and sandbox sessions to mount `/workspace` per conversation and expose `OPENSHIP_WORKSPACE_DIR`; optionally add artifact ↔ workspace import/export bridge.
7. **API & Frontend Workspace Explorer** — Add authenticated read-only HTTP routes for browsing/previewing the conversation filesystem workspace; update `apps/web` stores, `ConversationFiles` UI, and `GlobalSettings` capability toggles (cleaning up stale `workspace_search_files`).
8. **Security & Integration Verification Suite** — Verify path traversal, symlink/FIFO/hardlink/TOCTOU defenses, cross-conversation isolation, shared worker ↔ sandbox `/workspace` visibility, UID `1000` permissions, quota/scan limits, and backward compatibility with artifacts/`TaskInputBinding`.

---

## 4. Approved Architectural Decisions (User Sign-Off A1–A4)

- **A1 — Hybrid Execution Model (Approved):** Pure-Python stdlib file/search tools execute in `worker` directly on the mounted conversation directory; OpenSandbox mounts `/workspace` RW for code, `git`, builds, and test runners.
- **A2 — Unified Plan & Mutation Approval (Approved):** Reuse the existing plan approval mechanism (`mode`: `"auto"` vs `"copilot"`). When `mode == "auto"`, both the plan and conversation-local `mutating_local` workspace tools are accepted without triggering extra `plan_confirmation` / `expanded_scope` gates (including `for_each` and repairs). `mutating_external` remains strictly gated in all modes.
- **A3 — Clean Replacement, No Backward Compatibility (Approved):** Replace legacy `workspace_list_files` and `workspace_read_file` with the new path-based `workspace_*` filesystem tools (`workspace_list_dir`, `workspace_read_file`, `workspace_write_file`, `workspace_edit_file`, `workspace_mkdir`, `workspace_glob`, `workspace_grep`, `workspace_delete`, `workspace_move`). Legacy artifact-UUID read bindings (`bind_workspace_reads_for_step`, `validate_workspace_result` artifact coupling, and `ConversationWorkspace` storage_id coupling) are cleanly decoupled/removed; incompatible old workspace data may be dropped. Immutable `artifacts` (`ARTIFACT_ROOT`) remain for attachments, charts, `python_source_versions`, and `TaskStepAttempt` diagnostics.
- **A4 — API Read-Only Explorer in Phase 1 (Approved):** Mount `WORKSPACE_ROOT` `:ro` in `api` (browse/preview/download workspace files in UI; all mutations go through agent tools/worker).
- **Baseline Confirmed:** Pure-Python stdlib grep (`fixed_string=True` default + ReDoS-safe regex + scan caps, zero new dependencies) and soft disk quotas + pre-sandbox disk checks.

---

## Concurrency and writer authority

Answer to the review's Q1–Q2 (`docs/reviews/2026-12-11-workspace_filesystem_architecture_review.md` §4), recorded 2026-12-11:

1. **Authoritative writer:** the durable worker's `ConversationWorkspaceStore` is the authoritative writer of workspace bytes and the only writer that takes the per-conversation flock.
2. **Second writer: visible, not lock-respecting.** A mounted Python sandbox does not take the lock — it is a second writer, one sandbox per conversation (`uq_workflow_sandboxes_scope`, `sandboxes/models.py:62`) with a provider TTL, and the store's byte-level checks are what catch its writes. Measured 2026-12-13 (review §9): the bind mount is visible through the gVisor gofer in **both** directions — a sandbox write lands on the host and the store reads it back with a matching digest, a store write is readable inside the sandbox — while the guest lists `.workspace-lock` as an ordinary entry. Cooperation is byte-level (visibility plus the store's checks), never lock-level.
3. **No API writer:** the API explorer stays read-only per A4 and never writes workspace bytes.
4. **Concurrency model:** the expected process count is N API processes, 1 durable worker, and 1 sync consumer, so cross-process locking is required and DB row locks are not the mechanism for filesystem races.

**Evidence rule (Q4):** a plan deliverable is durable only when it is an artifact — `workspace_register_artifact` is the only producer of durable bytes from workspace work, a plan step's output alias must equal the `display_name` registered for the file, and workspace-only completion is not accepted.

---

## Open questions answered 2026-12-11

The review's five open questions (`docs/reviews/2026-12-11-workspace_filesystem_architecture_review.md` §4), answered:

- **Q1 — Who is the authority for workspace mutation?** The durable worker's store: the authoritative writer and the only flock-taking writer — see "Concurrency and writer authority".
- **Q2 — What is the concurrency model?** N API processes, 1 durable worker, 1 sync consumer; cross-process locking is required and DB row locks are not the mechanism for FS races — see "Concurrency and writer authority".
- **Q3 — Is a workspace optional per conversation?** No: every conversation has exactly one `ConversationWorkspace` row, created with the conversation.
- **Q4 — What counts as FS deliverable evidence?** A registered artifact only: `workspace_register_artifact` is the only producer of durable bytes from workspace work, a plan step's output alias must equal the file's registered `display_name`, and workspace-only completion is not accepted.
- **Q5 — Who owns filesystem garbage collection?** No sweeper process is added: `WorkflowSandbox` rows are swept by the purge gate reading `expires_at`, and stale `.openship-tmp-*` entries are pruned by workspace maintenance rather than left to accumulate.
