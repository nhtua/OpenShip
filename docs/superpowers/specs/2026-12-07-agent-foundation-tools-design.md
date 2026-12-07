---
type: spec
summary: Foundation agentic-tool layer for OpenShip — environment model, workspace_* contracts, content extraction, permissions, and phasing.
date: 2026-12-07
status: proposed
---

# Spec: Foundation Agentic Tools for OpenShip

**Design-only.** This document defines contracts and boundaries; it does not implement code, configs, migrations, or endpoints. Every claim about current behavior cites a verified anchor in §0. New tool IDs, codes, params, and caps are **Proposals** pending review; retained existing behavior is marked **Decision**.

## 0. Context, goals, non-goals

### Context

OpenShip agents today operate on a **logical conversation workspace** backed by immutable artifact snapshots. The delivered foundation is small and read-only:

- `apps/api/src/openship/workspace/tools.py` (282 lines) implements `list_workspace_files` and `read_workspace_file` over `Artifact` rows where `status == "ready"` and `mutability == "immutable"`.
- `apps/api/src/openship/workspace/schemas.py` (86 lines) fixes strict, frozen, `extra="forbid"` contracts.
- `apps/api/src/openship/workspace/service.py` (110 lines) binds a conversation to storage via `ensure_workspace`.
- `apps/api/src/openship/capabilities/definitions.py` lists both IDs in `_BUILTIN_IDS` (~L326–327) and wires handler/entry definitions at ~L921–977 with publication hook `_workspace_publication` -> `validate_workspace_result`, error mapper `_workspace_error`, and `safe_failure_code="workspace_unavailable"`.
- `apps/api/src/openship/capabilities/catalog.py` (~L505–546) declares `effect="read_only_local"`, `enablement_requirements=("operator_enabled","conversation_workspace")`, and limits `max_page_size=50`, `default_read_bytes=8192`, `max_read_bytes=16384`, `max_model_result_bytes=16*1024`.
- `docs/operations/tool-availability.md` makes Global Settings the availability control, with optional `TOOL_ENABLED_IDS` deployment ceiling.
- `docs/operations/opensandbox.md` establishes OpenSandbox + gVisor, a 1,800 s max sandbox lifetime, 30 s command limit, 1 CPU / 512 MiB, and states "networking, mounts, credentials and a shell tool remain absent/deferred."

The [cross-agent survey](../reviews/2026-12-07-agent-foundation-tools-survey.md) shows every studied agent converges on read/list/search/edit/write/exec; OpenShip has only list+read. This spec closes that gap without importing host-direct powers.

### Goals

1. Define a coherent **foundation capability catalog** mapped onto OpenShip's logical workspace and sandbox.
2. Specify concrete, strict contracts (params, result shape, error codes, truncation) for each tool.
3. Make **content extraction** first-class: search returns `file:line` previews without loading whole files; reads are bounded slices; overflow spills to an artifact with a pointer.
4. Integrate availability + HITL approvals with existing policy (two-axis safety).
5. Phase MVP vs later extensions and list decisions/proposals + verification lanes.

### Non-goals

- No application code, migrations, endpoints, configs, or test files in this task.
- No host-direct filesystem, shell, sudo, browser, or network access for agents.
- No new scheduler, artifact store, permission path, or operation ledger.
- No subagents/memory/skills/web/code-mode implementation here; they are later-phase proposals.
- No sandbox shell implementation: the exec contract is gated on a separate sandbox-design decision (§6 Q3).

## 1. Environment model

OpenShip uses three conceptual environments. **Agents never touch host disk directly**; file work flows through `workspace_*` tools over a logical layer, and execution happens in OpenSandbox/gVisor.

| Environment | Industry examples | OpenShip rule |
| --- | --- | --- |
| **Host-direct** | Hermes default; Codex `workspace-write`; Claude Code local shell | **Not exposed to agents.** No tool resolves host paths or runs host commands. |
| **gVisor sandbox** | Codex bubblewrap; OpenClaw sandbox; Pi "container instead of prompts" | Technical boundary. OpenSandbox + gVisor; profiles `standard`/`logs-data`/`iac-validation`/`devops-shell`; 1,800 s lifetime, 30 s command, no network/shell today. |
| **LOGICAL workspace** | Claude Code Read/Edit/Glob/Grep over a project | Conversation-scoped immutable artifact snapshots addressed by `artifact_id`, resolved through `ensure_workspace`. This is the only file surface. |

### Industry -> OpenShip mapping

| Industry tool | OpenShip equivalent | Status | Note |
| --- | --- | --- | --- |
| `list_directory` / `List` | `workspace_list_files` | **Decision (exists)** | Paginated immutable snapshots, not a live tree. |
| `Read` | `workspace_read_file` | **Decision (exists)** | Byte-range, UTF-8-boundary-safe, 8 KiB default / 16 KiB max. |
| `Grep` / content search | `workspace_search` | **Proposal** | `file:line` previews over text artifacts; no whole-file load. |
| `Glob` / `find` | `workspace_glob` | **Proposal** | Name/pattern match over snapshot metadata. |
| `Write` | `workspace_write_file` | **Proposal** | Creates a new immutable artifact version; no host path. |
| `Edit` | `workspace_edit_file` | **Proposal** | Exact-match edits against an artifact; read-baseline/`expected_sha256`. |
| `apply_patch` | `workspace_apply_patch` | **Proposal (later)** | Multi-artifact patch; depends on write/edit semantics. |
| `Bash` / `terminal` / `exec` | `workspace_exec` | **Proposal (later)** | Routes into OpenSandbox; blocked until the sandbox gains a shell contract. |
| read-before-write | `expected_sha256` / `base_artifact_id` | **Proposal** | Optimistic concurrency, no silent blind writes. |

**Host-direct powers with no direct equivalent** — whole-host FS, sudo/askpass, shell-rc interaction, persistent containers, browser CDP — are *not* mapped. Where an agent needs their outcome, the logical substitute is a bounded `workspace_*` read/write or a sandboxed `workspace_exec`.

## 2. Foundation capability catalog -> concrete contracts

Shared conventions:
- All argument/result models extend the existing strict contract style: `ConfigDict(extra="forbid", frozen=True, strict=True)` (`workspace/schemas.py`).
- Result payloads are capped at **16 KiB** (`max_model_result_bytes`) as today; overflow uses §3.
- Existing tools require an explicit `artifact_id`. **Proposal:** allow `artifact_id` to default to the latest ready immutable snapshot; this is not current behavior.
- Existing error codes are **not** redefined; new codes are marked **(proposed)**.

### 2.1 `workspace_list_files` — Decision (retain)

| Item | Contract |
| --- | --- |
| Args | `limit: int = 20` (1..50); `cursor: str \| None` (<=256) |
| Result | `workspace_id`, `items: WorkspaceFileSummary[]`, `next_cursor: str \| None` |
| Item | `id`, `version_id`, `name`, `media_type`, `size_bytes`, `sha256`, `source`, `created_at`, `originating_run_id`, `originating_operation_id` |
| Errors | `workspace_unavailable`, `invalid_cursor` |
| Pagination | Newest-first by `(created_at DESC, id DESC)`; cursor is opaque base64 `created_at\|artifact_id`. Retain. |

### 2.2 `workspace_read_file` — Decision (retain)

| Item | Contract |
| --- | --- |
| Args | `artifact_id: UUID`; `offset: int = 0` (>=0); `max_bytes: int = 8192` (4..16384) |
| Result | `workspace_id`, `artifact_id`, `version_id`, `sha256`, `media_type`, `size_bytes`, `offset`, `content`, `next_offset: int \| None` |
| Media | `text/plain`, `application/json` only |
| Errors | `workspace_unavailable`, `artifact_not_found`, `invalid_offset`, `invalid_utf8_boundary`, `artifact_unavailable` |
| Semantics | Byte offset must land on a UTF-8 boundary; shrink to fit 16 KiB. Keep. |

### 2.3 `workspace_glob` — Proposal

| Item | Contract |
| --- | --- |
| Args | `pattern: str` (required, 1..256, `*`/`?`/`**` over logical names); `path_prefix: str \| None`; `case_sensitive: bool = False`; `limit: int = 100` (1..500); `cursor: str \| None` |
| Result | `workspace_id`; `items: [{artifact_id, version_id, name, media_type, size_bytes, sha256, created_at}]`; `next_cursor`; `truncated: bool` |
| Errors | `workspace_unavailable`, `invalid_cursor`, `invalid_pattern` (proposed) |
| Ordering/limits | Newest-first; 100 default / 500 hard cap (CC 100 cap, Pi find 1,000); 30 s search timeout precedent. |
| Behavior | Matches snapshot **names** (metadata), never reads content. Gitignore semantics do not apply to a logical store; `path_prefix` replaces them. |

### 2.4 `workspace_search` — Proposal

| Item | Contract |
| --- | --- |
| Args | `query: str` (required, 1..1024); `mode: "content"\|"files"\|"count" = "content"`; `path_prefix: str \| None`; `include: str \| None` (name glob); `case_sensitive: bool = False`; `literal: bool = False`; `context_lines: int = 0` (0..5); `limit: int = 100` (1..500); `cursor: str \| None` |
| Result (content) | `workspace_id`, `mode`, `matches: [{artifact_id, version_id, name, line, column, preview, preview_truncated}]`, `next_cursor`, `truncated`, `omitted_matches` |
| Result (files/count) | `files: [{artifact_id, version_id, name, match_count}]`, `next_cursor`, `truncated` |
| Errors | `workspace_unavailable`, `invalid_cursor`, `invalid_pattern` (proposed), `artifact_unavailable` |
| Preview | One line per hit, max **500 chars**, truncated with `preview_truncated=True` (Pi 500-char precedent). Whole file is **never** loaded into context. |
| Limits | 100 hits default / 500 hard cap; `context_lines<=5`; debounce/regex timeout bounded like the 30 s search precedent. |
| Modes | `files` lists matching artifacts; `count` returns counts; `content` returns `file:line` rows. Matches ripgrep files/content/count. |

### 2.5 `workspace_write_file` — Proposal

| Item | Contract |
| --- | --- |
| Args | `name: str` (1..255 logical filename); `content: str` (max `settings.artifact_conversation_quota_bytes`); `media_type: str = "text/plain"`; `base_artifact_id: UUID \| None`; `expected_sha256: str \| None` |
| Result | `workspace_id`, `artifact_id`, `version_id`, `name`, `sha256`, `size_bytes`, `created_at`, `replaced_artifact_id: UUID \| None` |
| Errors | `workspace_unavailable`, `artifact_not_found`, `stale_base` (proposed), `invalid_content` (proposed), `quota_exceeded` (proposed), `media_type_unsupported` (proposed) |
| Semantics | Creates a **new immutable artifact version**; never mutates a prior snapshot. If `base_artifact_id`/`expected_sha256` is supplied and no longer current -> `stale_base`. Hermes-style "read baseline required" becomes explicit optimistic concurrency. |

### 2.6 `workspace_edit_file` — Proposal

| Item | Contract |
| --- | --- |
| Args | `artifact_id: UUID` (required); `edits: [{old_string: str, new_string: str}]` (1..20); `replace_all: bool = False`; `expected_sha256: str \| None` |
| Result | New artifact identity + `applied: int`, `diff` (unified), `sha256`, `size_bytes` |
| Errors | `workspace_unavailable`, `artifact_not_found`, `artifact_unavailable`, `edit_conflict` (proposed), `edit_not_found` (proposed), `stale_base` (proposed) |
| Semantics | Each `old_string` must match **exactly once** in the original artifact unless `replace_all`; edits are non-overlapping and matched against the original, not incrementally (Pi). Preserve CRLF/BOM; return a diff (OpenCode/Pi/CC). |

### 2.7 `workspace_apply_patch` — Proposal (later)

| Item | Contract |
| --- | --- |
| Args | `patch: str` (freeform multi-file add/update/delete sections) or `operations: [...]`; `expected_sha256` map |
| Result | Per-file success/failure, new artifact IDs, unified diff summary |
| Errors | `patch_parse_error` (proposed), `stale_base` (proposed), plus per-file existing codes |
| Semantics | Adopt only after write/edit land; must be atomic across the affected set or report a precise partial-failure disposition. OpenClaw/Codex/OpenCode precedent. |

### 2.8 `workspace_exec` — Proposal (later, sandbox-gated)

| Item | Contract |
| --- | --- |
| Args | `profile_id: str` (validated enabled profile); `command: str`; `workdir: str \| None` (logical sandbox path); `timeout_seconds: int = 30` (1..1800); `yield_ms: int = 10000` (250..30000); `background: bool = False` |
| Result | `session_id`; `status: "running"\|"exited"`; `exit_code: int \| None`; `stdout`/`stderr` previews; `stdout_artifact_id`/`stderr_artifact_id`; `truncated`; `next_cursor` |
| Errors | `sandbox_unavailable`, `profile_unavailable` (proposed), `command_rejected` (proposed), `command_timeout` (proposed), `output_too_large` (proposed) |
| Background | `session_id` + poll + stdin-write + kill (Codex/OpenClaw/CC); foreground timeout auto-backgrounds. |
| Output | Inline preview capped at 16 KiB; full output spills to an artifact (§3). |
| Gate | **Blocked**: `opensandbox.md` states a shell tool is absent/deferred, and Phase 7A agentic tasks sit behind the agentic-tasks feature flag. Do not advertise until a sandbox shell contract exists. |

## 3. Content extraction

The extraction contract is **search -> slice -> read**, never whole-file injection.

1. **Narrow names:** `workspace_list_files` or `workspace_glob` reduce the candidate set; glob hits return metadata only.
2. **Locate:** `workspace_search` returns compact `file:line` rows with <=500-char previews (Pi precedent) and never loads whole files (Hermes/Pi/CC/OpenCode).
3. **Slice:** `workspace_read_file` reads 8 KiB by default / 16 KiB max around `offset`; the model uses `next_offset` to continue.
4. **Mutate:** write/edit return a diff and new snapshot identity, not an echo of content.

**Window-scaled caps.** Follow OpenClaw: result cap scales with the model window — 16 KiB below 100k tokens, 32 KiB below 200k, 64 KiB above, and **never more than 30%** of the window. For MVP, retain the verified 16 KiB `max_model_result_bytes`; the scaling tier is a **Proposal** dependent on reliable context-window detection (§6 Q4).

**Spill-to-artifact with pointer.** When a result exceeds the cap:
- Persist the full result as a ready immutable artifact (media type `application/json` or `text/plain`).
- Return `{preview, truncated: true, artifact_id, next_offset}` so the agent paginates with `workspace_read_file`.
- Precedents: CC output->file (~30k inline, ~10k failure head+tail); OpenClaw 16/32/64k + owner-only spill; Hermes extract file + receipt. This reuses the existing artifact store; no new storage.

## 4. Safety and permissions

Existing policy is the foundation: Global Settings is authoritative; `TOOL_ENABLED_IDS` is an optional deployment ceiling (unset = managed settings only, empty = no tools, nonempty = allowlist). Tool policy changes do not replay blocked runs; a tool disabled before dispatch/publication is refused at that fence. Retain unchanged.

**Two-axis model:**

| Axis | Mechanism | Rule |
| --- | --- | --- |
| Technical boundary | OpenSandbox + gVisor; logical workspace isolation | Agents cannot reach host disk, network, or credentials; `workspace_read_file` treats content as untrusted data. |
| Approval policy | Global Settings + `TOOL_ENABLED_IDS` + HITL gates | Read-only tools need no per-call approval; mutating/apply boundaries require Copilot confirmation. |

**Risk tiers and enablement (Proposal):**
- Read-only: `workspace_list_files`, `workspace_read_file`, `workspace_glob`, `workspace_search` -> `effect="read_only_local"`, `enablement_requirements=("operator_enabled","conversation_workspace")` (matches existing).
- Mutating: `workspace_write_file`, `workspace_edit_file`, `workspace_apply_patch` -> `risk_tier="mutating_local"`, gated by HITL at **plan approval** and **apply boundary** (not every call), matching Phase 7A Copilot semantics and Codex `approval_policy`.
- Execution: `workspace_exec` -> sandbox profile + approval gate; never host.

Approvals should be remembered as project-scoped allow rules (CC/OpenCode/Codex precedent), with org hard-deny overriding project config. No silent privilege widening on retry.

## 5. Phasing

| Phase | Capability | Status |
| --- | --- | --- |
| **MVP (read-only)** | `workspace_list_files` (retain), `workspace_read_file` (retain), `workspace_glob`, `workspace_search` | Decisions: retain existing two; **Proposals** for glob/search. |
| **Phase 2 (mutating)** | `workspace_write_file`, `workspace_edit_file` | Proposal; requires write-version semantics (§6 Q1) and HITL gates. |
| **Phase 3 (execution)** | `workspace_exec` exec sessions | Proposal; blocked on sandbox shell contract (§6 Q3). |
| **Later** | `workspace_apply_patch`; subagents; memory; skills; web search/fetch; Code Mode | Proposals; each needs its own spec. |

**MVP success criteria:** an agent can list, glob, search (`file:line`), and read a bounded slice of a logical workspace file without loading whole files or touching host disk, within the 16 KiB result cap and existing policy.

## 6. Open questions

| # | Question | Needed decision |
| --- | --- | --- |
| Q1 | Write semantics over immutable snapshots: new artifact per write vs. a mutable workspace mode? | Product/data-model decision; blocks Phase 2. |
| Q2 | Logical addressing: flat `display_name` today vs. hierarchical `path_prefix`? | Determines `glob`/`search` path semantics. |
| Q3 | Sandbox shell: `opensandbox.md` says shell is absent/deferred; how is `workspace_exec` admitted? | Separate sandbox spec; blocks Phase 3. |
| Q4 | Reliable context-window detection for OpenClaw-style 16/32/64 KiB scaling? | Otherwise keep fixed 16 KiB. |
| Q5 | Scope for binary/PDF/notebook extraction: text only, or format-specific readers? | Influences `workspace_search`/`read` media types. |
| Q6 | Search implementation: linear scan over artifacts vs. an index? | Performance/latency for large workspaces. |
| Q7 | Approval persistence: project-scoped allow rules vs. per-conversation prompts? | UX/security decision. |
| Q8 | Retention/GC of spill artifacts and superseded versions? | Storage policy; reuses artifact quota. |

## 7. Verification and test strategy

Use **existing lanes only**; do not invent infrastructure. Stage changes first (`git diff --cached`), then from `apps/api/`:

```sh
# Affected credential-free modules (auto-sharded >10; pytest exit 5 fails)
uv run python scripts/run_selected_tests.py

# Narrow by target (credential-free)
uv run python scripts/run_selected_tests.py tests/test_workspace_*.py

# PostgreSQL lane (needs OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 + TEST_POSTGRES_URL)
uv run python scripts/run_selected_tests.py --pg-lane

# Acceptance / pre-push only
uv run python scripts/run_selected_tests.py --full-lane --pg-lane
```

Network-free baseline from the Phase 7A spec:

```sh
uv run ruff check .
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream'
```

**Required evidence:** contract/unit tests for strict schemas, pagination/cursor, UTF-8 offset boundaries, truncation/spill pointers, preview caps, exact-match edit conflicts, `stale_base`, policy disablement fences, and untrusted-content handling. Integration covers artifact publication via `validate_workspace_result`. Do not claim PostgreSQL/full-stack/live lanes from a network-free run.

## Sources checked during drafting

- Repository anchors in §0 (bounded reads), plus the [cross-agent survey](../reviews/2026-12-07-agent-foundation-tools-survey.md) and its per-agent sources.
- [Phase 7A design](./2026-11-08-phase7a-agentic-planning-and-execution-design.md): Copilot/Auto confirmation, shared budgets, sandbox-profile selection, existing test commands.
- [Tool availability](../../operations/tool-availability.md) and [OpenSandbox](../../operations/opensandbox.md): `TOOL_ENABLED_IDS` ceiling, gVisor profiles, 1,800 s/30 s limits, absent/deferred shell.
