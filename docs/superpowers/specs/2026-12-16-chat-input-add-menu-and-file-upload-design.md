---
type: spec
summary: Replace the chat composer "+" tool list with an Upload Files / Skills / GitHub Repo menu and wire browser file upload into the existing artifact store.
date: 2026-12-16
status: approved
---

# Spec: Chat Composer "+" Menu and File Upload

## Objective

The composer "+" menu (`ToolAttachmentMenu.vue`) lists every directly attachable tool
(Brave, Tavily, S3 storage, S3 metadata). Users rarely pick tools by hand, and the list
grows with the catalog until it overflows the popover.

Replace the direct-tool list with three fixed entries. Make "Upload Files" work end to end:
the browser stores the file as a conversation artifact, attaches it to the next turn, and
the agent can read it or pass it to tools.

User stories:

1. As a user, I open "+" and see a short, stable menu: **Upload Files**, **Skills**, **GitHub Repo**, each with an icon.
2. As a user, I pick one or more local files, see them as chips above the textarea, remove any chip, and send them with my message.
3. As the agent, I see the attached files in the turn and can read them (`workspace_read` on `uploads/<name>`) or pass their artifact ids to tools (`python_execute` / analysis `input_ids`).

## What already exists (no backend work required for v1)

| Piece | Location | Behavior |
|---|---|---|
| Upload route | `apps/api/src/openship/artifacts/routes.py:250` `POST /api/conversations/{id}/artifacts` | Raw body. Headers: `Content-Type` (`text/plain` or `application/json` only), `Digest: sha-256=<base64>`, `Idempotency-Key`, `X-Artifact-Name` (percent-encoded UTF-8, no `/` or `\`, ≤255 bytes). Returns `ArtifactSummary` (201, or 200 on idempotent replay). |
| Limits | `apps/api/src/openship/config.py:121-131` | 8 MiB per file; 2 incomplete uploads per conversation; 100 files / 128 MiB per conversation; 1000 files / 1 GiB per project. |
| Turn attachment | `apps/api/src/openship/runs/schemas.py:42` `TurnSubmitRequest.artifact_ids` | ≤20 distinct ids, owned by the conversation. Requires `enable_tools=true` (`runs/service.py:1270`). Becomes `execution.selected_artifacts`. |
| Agent visibility | `runs/task_graph.py:381`, `runs/nodes/planning.py:528` | Conversation files listed in the prompt as untrusted metadata; selected artifacts pinned for tools. |
| Workspace copy | `messaging/workspace_sync_consumer.py:209` | Each ready upload is copied to workspace `uploads/<sanitized name>` (collision: `uploads/<stem>-<id8><ext>`), so `workspace_read` can read it. |
| Files panel | `components/chat/ConversationFiles.vue`, `stores/artifacts.ts` | Lists, previews, downloads, deletes artifacts. No upload call yet. |

## Scope

In scope:

- Remove the "Attach one tool to run it directly" section and its composer state.
- New menu entries with icons; "Upload Files" functional.
- Browser upload client, attachment chips, `artifact_ids` on send.

Out of scope (separate specs):

- Skills runtime (`SkillDescriptor` at `capabilities/contracts.py:579` is a placeholder) and GitHub repo import (no connector exists).
- New media types beyond `text/plain` and `application/json` (needs an Alembic migration of `ck_artifacts_media_type`).
- Drag-and-drop and paste upload.

## Requirements

### R1 Menu

- Trigger stays the "+" button. Popover header: "Add to this message".
- Keep the existing "Let the model use tools automatically" toggle (above the removed section in the screenshot).
- Below a divider, three `role="menuitem"` rows, icon + label, from `PRIME_ICON_NAMES`:

| Item | Icon | v1 behavior |
|---|---|---|
| Upload Files | `cloud-upload` | Opens a hidden `<input type="file" multiple>` |
| Skills | `book` (matches sidebar) | Disabled, secondary text "Coming soon" |
| GitHub Repo | add `github` to `PRIME_ICON_NAMES` (`tests/UIPrimitives.test.ts` verifies the glyph exists in installed primeicons) | Disabled, secondary text "Coming soon" |

- Keyboard: existing open/close, Escape, and focus-return behavior is preserved; disabled items are skipped by arrow keys.
- Menu height no longer depends on the capability catalog.

### R2 Remove direct tool attach (frontend only)

- Delete from `ToolAttachmentMenu.vue`: `directCapabilities`, `attach` emit, `selectedCapabilityId`/`capabilities` props, label/unavailable helpers.
- Delete from `ChatInput.vue`: `attachedCapability`, search/S3 fields (`maxResults`, `bucketName`, `bucketRegion`, connector pickers used only by direct attach), the `search` emit, and the attached-tool chip.
- Delete `@search="handleSearch"` and `handleSearch` in `ChatView.vue` if nothing else calls it.
- Keep backend `POST /runs/{id}/tools`, `runsApi.submitTool`, and `chat.submitToolSearch` unchanged: `views/ConnectorSettingsView.vue:135` still calls `submitToolSearch`.

### R3 Upload

- Accepted files: classify on the client by extension.
  - `application/json`: `.json`.
  - `text/plain`: `.txt .md .csv .tsv .log .yaml .yml .toml .ini .cfg .conf .env.example .xml .html .sql .sh .py .js .ts .tf .hcl .go .rs .java .rb .dockerfile`, plus files named `Dockerfile` or `Makefile`.
  - Also reject a file whose first 8 KiB is not valid UTF-8 (`TextDecoder('utf-8', { fatal: true })`).
  - `<input accept>` lists the same extensions.
- Reject before network: size > 8 MiB, unsupported type, more than 20 attached files on this message. Show one inline error per rejected file under the composer (`role="alert"`).
- Upload per file with headers: `Content-Type`, `Digest: sha-256=<base64 of crypto.subtle.digest>`, `Idempotency-Key: crypto.randomUUID()` (fixed per file attempt, reused on retry), `X-Artifact-Name: encodeURIComponent(name)`.
- At most 2 uploads in flight per conversation (server limit); queue the rest.
- No conversation yet: create one via the existing `createAndOpenConversation('New Conversation')` before the first upload.
- Map server errors to text: `413 artifact_too_large`, `415 unsupported_artifact_type`, quota exceeded, `409` archived conversation, `503 artifact_storage_unavailable`.

### R4 Attachment chips

- Chips render in the existing chip row (`ChatInput.vue` `mt-2 flex ... gap-2`), with file name, size, state (`uploading` spinner / `ready` / `failed` with retry), and a remove button (`aria-label="Remove <name>"`).
- Removing a ready chip detaches it from the message only. It does not delete the artifact.
- Chips are per conversation draft and clear after a successful send.

### R5 Send

- While any chip is `uploading`, Send is disabled with title "Waiting for uploads".
- On send with ≥1 ready chip: payload includes `artifact_ids` (ready ids, chip order) and `enable_tools: true`, because the server rejects artifacts without tools. The automatic-tools chip turns on for that message.
- `replyContext` sends (clarification replies) do not carry attachments; hide the Upload item while `replyContext` is true.
- After send, refresh `artifacts.loadConversation(conversationId)` so the Files panel shows the upload.

## Tech Stack

Vue 3 `<script setup>` + TypeScript, Pinia, axios (`services/api.ts`), Tailwind, PrimeIcons via `components/common/Icon.vue`, Vitest + Vue Test Utils. No new dependencies.

## Commands

```
cd apps/web && npx vitest run tests/ToolAttachmentMenu.test.ts tests/ChatInput.test.ts tests/artifactsUpload.test.ts
cd apps/web && npm run typecheck
cd apps/web && npm run build
cd apps/web && npm run test:run              # full web suite before push
cd apps/api && uv run python scripts/run_selected_tests.py --explain   # confirm no API modules affected
```

## Project Structure

```
apps/web/src/components/chat/ToolAttachmentMenu.vue   → "+" menu (rename to ComposerAddMenu.vue is optional; keep file to limit churn)
apps/web/src/components/chat/ChatInput.vue            → chips, send gating, file input
apps/web/src/components/common/icons.ts               → add 'github'
apps/web/src/services/api.ts                          → artifactsApi.upload
apps/web/src/lib/uploadFiles.ts                       → classify, digest, encode name (pure functions)
apps/web/src/stores/chat.ts                           → sendMessage options.artifactIds
apps/web/src/views/ChatView.vue                       → upload handler, conversation bootstrap, remove handleSearch
apps/web/tests/                                       → Vitest specs
```

## Code Style

Match existing files: `<script setup lang="ts">`, typed props with `withDefaults`, typed `defineEmits`, `data-testid` on interactive rows, Tailwind utility classes copied from current menu rows.

```ts
// lib/uploadFiles.ts
export async function sha256Digest(bytes: ArrayBuffer): Promise<string> {
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))
  return `sha-256=${btoa(String.fromCharCode(...hash))}`
}
```

## Testing Strategy

- Unit (`tests/uploadFiles.test.ts`): extension classification, UTF-8 rejection, digest header against a known vector, name encoding.
- Component (`tests/ToolAttachmentMenu.test.ts`): three items with icons; Skills/GitHub disabled; no tool names rendered even when `capabilities` has Brave/Tavily/S3; automatic toggle still emits.
- Component (`tests/ChatInput.test.ts`): file selection emits upload; chip states; remove; Send disabled while uploading; send emits `artifactIds` and `enableTools: true`. Delete tests for direct tool attach and S3 fields.
- Store/API (`tests/artifactsUpload.test.ts`): axios call has the four headers and raw body; concurrency cap of 2; error-code mapping.
- No API test changes expected; the backend contract is unchanged.

## Boundaries

- Always: reuse the existing upload route and `artifact_ids`; keep the automatic-tools toggle; run typecheck and the targeted Vitest files before each commit.
- Ask first: widening allowed media types (DB constraint + migration); changing `artifact_upload_max_bytes`; deleting `runsApi` tool command methods or backend `/tools`; renaming components.
- Never: send file bytes inside the turn payload; trust client media type on the server; delete artifacts when a chip is removed; touch `.git/`.

## Success Criteria

1. Opening "+" shows the auto-tools toggle and exactly three items: Upload Files, Skills, GitHub Repo, each with an icon. No capability names appear, regardless of catalog size.
2. Selecting a ≤8 MiB `.md` file shows an uploading chip, then ready; the file appears in the Files panel and in workspace `uploads/`.
3. Sending with the chip submits `artifact_ids=[<id>]` and `enable_tools=true`; the agent answers a question about the file contents (manual check against a running stack).
4. A 9 MiB file, a `.png`, and a 21st file are rejected client-side with visible messages and no network request.
5. Skills and GitHub Repo are disabled and announce "Coming soon" to screen readers.
6. `npm run typecheck`, `npm run build`, and `npm run test:run` pass.

## Open Questions

1. **File types:** v1 limits to text and JSON (server constraint). Do you need CSV as `text/csv`, images, or PDF now? That requires a migration and is out of scope unless approved.
2. **Skills / GitHub Repo:** OK to ship as disabled "Coming soon" items, or hide them until implemented?
3. **Direct tool attach removal:** confirm the S3 bucket fields and direct Brave/Tavily search path can be deleted from the composer. The backend `/tools` endpoint stays.
4. **Forced tools:** attaching a file turns on `enable_tools` for that message (server requirement). Acceptable, or should the server relax `runs/service.py:1270` instead?
