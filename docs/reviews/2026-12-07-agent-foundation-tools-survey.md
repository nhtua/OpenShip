---
type: research
summary: Sourced survey of foundation agent tools across seven agent CLIs, with a consolidated capability baseline and OpenShip design implications.
date: 2026-12-07
status: research-complete
---

# Foundation Agent Tools: Cross-Agent Survey

## Scope and status

Consolidation of three independent web-research reports (OpenCode/Pi, OpenClaw/Hermes, industry baseline) dated 2026-12-07. **Research only, not design or implementation.** Items not verifiable from official sources are marked **[unverified]**. Source URLs are kept per agent.

## 1. OpenCode

Rows: <https://opencode.ai/docs/tools/> unless noted.

| Tool | Notable params / limits |
| --- | --- |
| `read` | `path`,`offset`,`limit`; numbered lines; 2,000 lines & 50 KiB/page; images/PDF <=20 MiB |
| `glob`/`grep` | glob `pattern`,`path`,`hidden`,`limit` def 100; grep regex or `literal`,`include`,`caseSensitive`,`limit` def 100; 30s; `file:line` previews |
| `edit`/`write`/`patch` | edit `oldString` unique unless `replaceAll`; write creates parents; multi-file patch `*** Add/Update/Delete File`, GPT only |
| `shell`/web | shell `command`,`workdir`,`timeout` def 2 min fg,`background`, large output shortened/full in managed file, scanner splits commands; fetch <=120s; big output -> managed storage |
| `question`/`subagent`/`execute`/perms | question pauses + choices; subagent background resumable, depth 1; Code Mode JS no FS; ordered permissions LAST-wins, saved approvals, org hard-deny |

Notes: per-tool gates (grep on pattern, shell on scanner-split text); Code Mode/subagents are context levers; V1->V2 renames show catalog churn. **[unverified]** V1-only `todowrite`/`todoread`, `lsp`, `doom_loop` absent from V2 docs.

## 2. Pi

Rows: `packages/coding-agent/src/core/tools/*.ts` + `docs/settings.md`.

| Tool | Notable params / limits |
| --- | --- |
| `read` | `path`,`offset` (1-indexed),`limit`; streams; HEAD-truncated 2,000 lines/50 KB -> "Use offset=N"; auto-resized images |
| `write`/`edit` | write overwrite; edit `edits[]{oldText,newText}` unique in ORIGINAL, non-overlapping; returns diff; strips BOM, preserves CRLF |
| `bash` | `command`,`timeout` sec (no default); TAIL-truncated 2,000 lines/50 KB; full -> temp file; exit_code + wall_time; kills process tree |
| `grep`/`find`/`ls` | grep `file:line`, lines >500 chars truncated, `context`,`limit` def 100, gitignore-aware; find def 1,000, ls 500, both 50 KB |
| Defaults/codemode | `read,bash,edit,write`; `+x`/`-x` deltas; read-only preset `read,grep,find,ls`; codemode JS off by default |

Notes: deliberate non-features: no todos (TODO.md), no plan mode (PLAN.md), no subagents (tmux), no background bash, no permission prompts ("YOLO"; container instead), no web tools (curl); MCP rejected for token bloat. Tools <1,000 tokens; Operations interfaces for remote/SSH; internal todo state and black-box subagent handoff are cited anti-patterns.

## 3. OpenClaw

Gateway runtime; sandbox OFF by default. Sources: <https://docs.openclaw.ai/tools>, `/tools/exec`, `/gateway/background-process`, `/concepts/memory`.

| Tool | Notable params / limits |
| --- | --- |
| `exec`/`process` | `yieldMs` def 10s max 120s, `background` durable, `timeoutSeconds` def 1800, `pty`,`host`,`elevated`,`ask`; 200k aggregate; process list/poll/log/write/kill, 16 svc/session |
| `read`/`write`/`edit`/`apply_patch` | read offset/limit, cursor-in-long-line, <=3 filename suggestions; edit exact + fuzzy unicode; patch workspaceOnly. **[unverified]** read param page and write/edit spec |
| web/memory | search count 1-10, 15-min cache, 20k budget, untrusted-wrap; fetch 20k/750k, SSRF; hybrid memory over `MEMORY.md`/`USER.md`/dated MD |
| subagents/ask_user | own session, announce-back, fork/fresh, worktree, depth caps; ask_user pauses; secrets hide creds; browser params **[unverified]** |

Results capped by window: **16k chars (<100k tok), 32k (<200k), 64k (>=200k), never >30%**; overflow -> head+tail; full -> owner-only file. Three layers: sandbox=WHERE (off|non-main|all; workspaceAccess none|ro|rw), tool policy=WHICH (allow/deny; deny wins), elevated=exec-only escape with approvals. Anti-pattern: denying write/edit is not read-only exec.

## 4. Hermes

Host-direct default. Source: <https://github.com/NousResearch/hermes-agent> (`website/docs/.../tools.md`, `tools-reference.md`, `tools/*.py`).

| Tool | Notable params / limits |
| --- | --- |
| `terminal`/`process_manage` | `background`->`session_id`, `notify_on_complete`+heartbeat, timeout 180s, read_file>cat / search_files>grep; process list/poll/log/wait/kill, keep 64/7d, 200k tail |
| `read_file`/`write_file`/`patch` | read `"N|CONTENT"`, offset/limit, ~100k -> `next_offset`, >10 MB refused; write requires read baseline, syntax-check new errors; patch 9 fuzzy + diff |
| `search_files`/`execute_code` | ripgrep content+name, **[unverified]** output modes; execute_code for 3+ chained calls / filter big outputs |
| web/memory/todo/delegate | web <=5 results, extract 15k head+tail + disk; FTS5 session search; nested todos, clarify 1-5; delegate own context, final summary only |

Host-direct powers needing logical equivalents: whole-host FS, sudo prompts, shell-rc interactions, persistent Docker, backend swap `local|docker|ssh|modal|daytona|vercel_sandbox|singularity|sprites`.

## 5. Claude Code

Source: <https://code.claude.com/docs/en/tools-reference>.

| Tool | Behavior |
| --- | --- |
| Read/Write/Edit | read <=25k tok/call, >256 KB refused; write read-before-overwrite; edit exact unique or `replace_all`, read-before-edit, non-UTF8 refused |
| Bash | 2 min def / 10 min ceiling; output->file, inline ~30k; failure ~10k head+tail; 5 GB kill; bg 30 min/2 h; timeout auto-bg |
| Glob/Grep | glob `**`, mtime sort, 100-file cap+flag, gitignore NOT respected by default; grep files/content/count, glob+type, offset+head_limit, respects gitignore |
| Web | search <=8/call, titles+URLs, 200/session; fetch answers a question, first 100k, 15 min cache, localhost refused |
| Agent/Tasks/perms | subagent own context/tools/maxTurns, final only; Tasks one `in_progress`; rules `Tool(specifier)`, modes default/acceptEdits/plan/auto/bypassPermissions, AskUserQuestion, checkpointing |

## 6. Codex CLI

Source: <https://github.com/openai/codex> (`codex-rs/core/src/tools/...`), <https://developers.openai.com/codex/sandboxing>.

| Tool | Behavior |
| --- | --- |
| exec/write_stdin | PTY, `yield_time_ms` def 10s (250-30000), `max_output_tokens` 10k, output or `session_id`; stdin `session_id`+chars, poll 5s-300s |
| apply_patch/update_plan | freeform Lark `*** Add/Update/Delete File`, `@@` hunks; plan steps, <=1 in_progress |
| web/view_image | search/open_page/find_in_page; local path -> data URL |
| perms/sandbox | `request_permissions`; sandbox read-only/workspace-write/danger-full-access; Seatbelt macOS, bubblewrap Linux/WSL2; approval on-request/never; AGENTS.md |

No dedicated read/edit/glob tools — file work via exec + apply_patch. Landlock **[unverified]** (bwrap is the Linux mechanism).

## 7. Gemini CLI

Source: <https://github.com/google-gemini/gemini-cli> (`docs/tools/`, `docs/cli/checkpointing.md`, `docs/core/subagents.md`).

| Tool | Behavior |
| --- | --- |
| read/list/write/replace | read `offset`/`limit`; list ignore globs; write confirmation; replace exact unique or `allow_multiple`, required `instruction` |
| glob/grep_search | glob newest-first, case/gitignore flags, skips node_modules/.git; grep regex/include, git grep else fallback, `File:`+`L##` |
| run_shell_command | `command`,`dir_path`,`is_background`; JSON stdout/stderr/exit; inactivityTimeout; prefix allowlist splits `&&`/`;`/`||` |
| web/todos/plan | grounded search + citations; fetch <=20 URLs, SSRF/IP pinning; todos one in_progress; plan-mode approval; shadow-git checkpoint off by default |

`read_many_files`/`search_file_content` not in current docs (legacy names; today `glob`/`grep_search`) — **[unverified]** as separate tools.

## 8. Consolidated foundation-capability baseline

| Capability | Baseline shape | Bounds copied from the field |
| --- | --- | --- |
| Path search / list | glob (mtime/newest sort, truncation flag, gitignore-aware); list dir with ignore support | CC 100-file cap; Pi find 1,000, ls 500; 50 KB; Gemini ignore globs |
| File read | numbered read + offset/limit paging | CC <=25k tok/call, >256 KB refused; Pi 2,000 lines/50 KB |
| Content search | ripgrep files/content/count, glob+type filters, offset/head_limit | CC/Pi/OpenCode ~100 lines def; never loads whole files |
| Write / edit / patch | full write read-before-overwrite; exact-match unique or replace_all; multi-file patch | Hermes refuses unread/stale; CC read-before-edit; Gemini confirmation |
| Exec | shell + timeout, background sessions, stdin-write, kill; timeout auto-backgrounds | CC 2 min/10 min; Codex yield 10s; OpenClaw 30 min; Hermes 180s |
| Output | inline cap + overflow to disk with pointer; failure = smaller head+tail | CC inline ~30k, failure ~10k; OpenClaw 200k aggregate, 16/32/64k window caps |
| Web | search (titles/URLs) then fetch (char cap, cache TTL, SSRF block) | CC 100k fetch; OpenClaw 20k; Gemini <=20 URLs |
| Scaffolding | todo/plan (one in_progress), subagents (isolated context, final only), memory tiers, skills, checkpoint/rewind | all seven |
| Permissions | rule lists `Tool(specifier)` allow/ask/deny + modes + HITL gates | CC, OpenCode, Gemini; Codex sandbox x approval |

## 9. Cross-cutting design decisions

1. **Exact-match edit + uniqueness + read-before-edit.** Errors teach retry; fuzzy patch and blind write are cited anti-patterns (CC, Hermes, OpenClaw, Pi).
2. **Two-axis safety.** Sandbox is the technical boundary (read-only/workspace-write/full); approval policy is *when to stop* (on-request/never); approvals become remembered rules (Codex, CC).
3. **Exec lifecycle as a session.** session id + poll + stdin-write + kill + unattended limits; fg timeout auto-backgrounds (Codex, OpenClaw, CC).
4. **Search -> slice -> read economics.** Grep returns `file:line` previews, read a bounded slice second, never whole files (Hermes, Pi, CC, OpenCode).
5. **Big output spills to a file with a pointer.** Context holds head+tail plus "Full output: `<path>`"; OpenClaw scales caps to the context window, never >30%.
6. **Subagent isolation.** Fresh context, explicit tool allowlist, parent sees only the final report (CC, OpenClaw, Hermes, Gemini).
7. **HEAD truncation for reads, TAIL for exec**, both with continuation hints ("use offset=N", "limit=2x").
8. **Write safety.** Read-baseline before overwrite, exact/fuzzy edit, syntax-checked diffs; patch beats sed.
9. **Trust at the boundary.** Untrusted-wrap external content and redact secrets from transcripts (OpenClaw, Hermes).
10. **Catalog churn is a cost.** V1->V2 renames and model-specific surfaces show the maintenance burden of large built-in catalogs (OpenCode, Pi).

## 10. OpenShip implications

- Delivered `workspace_list_files`/`workspace_read_file` are the logical-workspace analogue of Claude Code `List`/`Read`; the contract transfers, but OpenShip addresses **immutable artifact snapshots by ID**, not host paths.
- Add a read-only search layer (`workspace_search`, `workspace_glob`) returning `file:line` previews; maps to `Grep`/`Glob` without loading artifacts whole.
- Search/slice/read plus window-scaled caps and spill-to-artifact pointers fit OpenShip's existing `max_model_result_bytes = 16 KiB` and artifact store.
- Hermes host-direct powers (whole-host FS, sudo, shell rc, persistent containers) need logical substitutes: writes become new artifact versions through a gated tool; execution goes through OpenSandbox/gVisor, never host disk.
- Map OpenCode/CC allow-ask-deny and Codex approval policy to OpenShip's `TOOL_ENABLED_IDS` + Global Settings ceiling, with HITL at plan/apply boundaries; gVisor is the technical boundary.
- Pi's "sandbox instead of prompts" and Hermes backend-swap confirm the logical-workspace + sandbox seam; the missing pieces are a uniform exec-session and write contract.

## Unverified / limitations

- OpenCode V1-only tools (`todowrite`, `lsp`, `doom_loop`).
- OpenClaw `read` parameter page, `write`/`edit` spec, browser params.
- Hermes `search_files` output-mode registry text.
- Codex Landlock (bwrap confirmed as the Linux mechanism).
- Gemini `read_many_files` / `search_file_content` as current separate tools.

## Sources

- OpenCode: <https://opencode.ai/docs/tools/>, <https://opencode.ai/docs/permissions/>, <https://opencode.ai/docs/agents/>
- Pi: <https://github.com/badlogic/pi-mono>, <https://pi.dev>, <https://mariozechner.at/posts/2025-11-30-pi-coding-agent/>
- OpenClaw: <https://docs.openclaw.ai/tools>, <https://docs.openclaw.ai/gateway/background-process>, <https://docs.openclaw.ai/concepts/memory>
- Hermes: <https://github.com/NousResearch/hermes-agent>
- Claude Code: <https://code.claude.com/docs/en/tools-reference>
- Codex CLI: <https://github.com/openai/codex>, <https://developers.openai.com/codex/sandboxing>
- Gemini CLI: <https://github.com/google-gemini/gemini-cli>
