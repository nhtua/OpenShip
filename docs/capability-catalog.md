---
type: reference
summary: The built-in capability catalog — ids, operations, risk tiers, and limits the registry publishes for models, gates, and the web policy panel.
status: current
date: 2026-12-13
---

# Capability catalog

Every built-in capability is declared once, in `apps/api/src/openship/capabilities/catalog.py`, and published through the definition registry (`definitions.py`). The registry is the only door: ids, operations, limits, and risk tiers here are the ones the gateway, the tool policy, and the web settings panel enforce. There is no compatibility shim — retired ids are gone from every surface at once.

## Workspace capabilities

The workspace family is five capabilities. Review S1 collapsed the former ten (four read tools and three filesystem tools each had their own id); the four read operations now share `workspace_read` and the three filesystem operations share `workspace_fs`, both selected by an `operation` field. The remaining three keep their own doors.

### `workspace_read`

- **Operations:** `list_dir`, `read_file`, `glob`, `grep`
- **Effect / tier:** `read_only_local`
- **Enablement:** operator-enabled plus a conversation workspace
- **Limits (union of the merged operations):** `max_page_size` 500, `default_read_bytes` 12288, `max_read_bytes` 16384, `max_results` 500, `max_matches` 200, `max_model_result_bytes` 16384
- Reads or searches the conversation workspace: lists directories, reads bounded numbered file lines, matches glob patterns, and greps text files. Reserved names (for example the conversation manifest) never appear in listings or results.

### `workspace_fs`

- **Operations:** `mkdir`, `move`, `delete`
- **Effect / tier:** `mutating_local`
- **Enablement:** operator-enabled plus a conversation workspace
- **Limits:** `max_model_result_bytes` 16384
- Manages directories and entries: creates directories, moves or renames entries, and deletes files or directories. Every operation stays inside the conversation workspace root; reserved names are rejected.

### `workspace_write_file`, `workspace_edit_file`, `workspace_register_artifact`

- **Effect / tier:** `mutating_local`; **limits:** `max_model_result_bytes` 16384 each
- Unchanged by the merge: they keep their own ids, their own argument and result models, and their approval surface. Only `workspace_register_artifact` declares an output policy (`workspace-file`, immutable), so a plan step can name the registered file as its deliverable.

## Other built-in capabilities

| Id | Effect | Notes |
| --- | --- | --- |
| `brave_web_search` | `read_only_external` | Web search via the Brave connector. |
| `tavily_web_search` | `read_only_external` | Web search via the Tavily connector. |
| `aws_check_connection` | `read_only_external` | Explicit AWS role readiness check; not model-selectable. |
| `aws_s3_bucket_storage` | `read_only_external` | CloudWatch storage metrics for an allowed S3 bucket. |
| `aws_s3_bucket_metadata` | `read_only_external` | Bucket metadata for an allowed S3 bucket. |
| `aws_read_catalog` | `read_only_external` | Discovers resources visible to the project's AWS role. |
| `aws_read` | `read_only_external` | Supported read operations against allowed AWS targets. |
| `sandbox_analysis` | `read_only_external` | Operator-provisioned sandbox analysis. |
| `download_file` | `read_only_external` | Downloads a file into the workspace. |
| `python_execute` | `read_only_external` | Sandboxed Python execution; requires the sandbox runtime. |
| `web_fetch` | `read_only_external` | Fetches a URL into a bounded observation. |

## Rules the catalog enforces

- **Limits never loosen on merge.** A merged manifest's `limits` are the union of its operations' declared limits: every named key keeps the value any merged operation declared (the maximum). No cap, tier, tombstone door, reserved-name filter, authorization check, or output policy may be weakened by a merge.
- **No shims.** A retired capability id is removed from the catalog, the registry, `TOOL_ENABLED_IDS` expectations, the web toggles, and fixtures in the same change. Dispatchers accept only the merged ids.
- **Upgrading `TOOL_ENABLED_IDS`.** `TOOL_ENABLED_IDS` is a deployment ceiling, not a default allow-list: unset is the default (`.env.example` says to leave it unset) and means no ceiling, so normal operator enablement applies and the merge had no populated default list to migrate.
  A deployment that set one must rewrite it for the merge `1c60f673`: list the five post-merge ids `workspace_read`, `workspace_fs`, `workspace_write_file`, `workspace_edit_file`, `workspace_register_artifact`.
  Drop the retired ids: `workspace_list_dir`, `workspace_read_file`, `workspace_glob`, `workspace_grep`, `workspace_mkdir`, `workspace_move`, `workspace_delete`.
  A stale ceiling fails closed, not open: retired ids match no capability, so every workspace tool falls outside the ceiling and is disabled, and no tool is enabled that should not be. Check here first when a deployment reports missing workspace tools after an upgrade.
- **Schema versions.** Merged multi-operation manifests are schema version 2 (the only version with an `operations` field); single-operation manifests stay version 1.
