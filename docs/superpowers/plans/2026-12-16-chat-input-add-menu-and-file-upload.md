# Chat Composer "+" Menu and File Upload Implementation Plan

> **For agentic workers:** Use subagent-driven development or execute task by task. Steps use checkbox (`- [ ]`) syntax. Read only the spec section named in each task.

**Spec:** `docs/superpowers/specs/2026-12-16-chat-input-add-menu-and-file-upload-design.md` (status: proposed — resolve its Open Questions before T3).

**Goal:** Replace the direct-tool list in the composer "+" menu with Upload Files / Skills / GitHub Repo, and make Upload Files attach artifacts to the next turn.

**Architecture:** Frontend only. Reuse `POST /api/conversations/{id}/artifacts` for bytes and `TurnSubmitRequest.artifact_ids` for attachment. The workspace sync consumer already copies uploads to `uploads/`. No new tables, services, or dependencies.

## Dependency order

```
T1 menu ──► T2 remove direct attach ──► T5 chips + send gating ──► T6 ChatView wiring ──► T7 verify
T3 upload lib ──► T4 upload API client ──┘
```

T1 and T3 can run in parallel. T2 and T4 can run in parallel.

## Tasks

- [x] **T1 Menu items** (spec R1)
  - Add `'github'` to `PRIME_ICON_NAMES` in `components/common/icons.ts`.
  - In `ToolAttachmentMenu.vue`: header "Add to this message"; keep the auto-tools toggle; replace the direct-tool section with three `role="menuitem"` rows (`cloud-upload` Upload Files, `book` Skills, `github` GitHub Repo). Skills and GitHub Repo `disabled` with "Coming soon". Emit `upload-files` on Upload Files and close the menu. New prop `uploadDisabled` hides/disables Upload Files.
  - Accept: menu renders the toggle plus exactly three items; no capability labels even when `capabilities` contains Brave/Tavily/S3.
  - Verify: `cd apps/web && npx vitest run tests/ToolAttachmentMenu.test.ts tests/UIPrimitives.test.ts`
  - Files: `components/common/icons.ts`, `components/chat/ToolAttachmentMenu.vue`, `tests/ToolAttachmentMenu.test.ts`

- [x] **T2 Remove direct tool attach from composer** (spec R2)
  - Remove `capabilities`/`selectedCapabilityId` props and `attach` emit from the menu.
  - In `ChatInput.vue` remove `attachedCapability`, `isS3ReadTool`, `maxResults`, `bucketName`, `bucketRegion`, direct-attach connector pickers, the attached-tool chip, the `search` emit and its branch in `handleSubmit`. Keep the automatic-tools chip and its AWS selector.
  - In `ChatView.vue` remove `@search="handleSearch"` and `handleSearch` (line ~732). Keep `chat.submitToolSearch` (used by `ConnectorSettingsView.vue:135`).
  - Delete now-dead tests for direct attach / S3 fields in `tests/ChatInput.test.ts`; keep auto-tools tests.
  - Accept: `grep -n "attachedCapability\|isS3ReadTool\|emit('search'" apps/web/src` returns nothing; typecheck passes.
  - Verify: `cd apps/web && npm run typecheck && npx vitest run tests/ChatInput.test.ts tests/ToolAttachmentMenu.test.ts`
  - Files: `ToolAttachmentMenu.vue`, `ChatInput.vue`, `views/ChatView.vue`, `tests/ChatInput.test.ts`

- [x] **T3 Upload helpers** (spec R3, first three bullets)
  - New `src/lib/uploadFiles.ts` with pure functions: `classifyUpload(file): 'text/plain' | 'application/json' | null` (extension list + `Dockerfile`/`Makefile`), `isUtf8Prefix(file): Promise<boolean>` (first 8 KiB, `TextDecoder` fatal), `sha256Digest(bytes): Promise<string>` (`sha-256=<base64>`), `encodeArtifactName(name)`, `UPLOAD_ACCEPT` string, `MAX_UPLOAD_BYTES = 8 * 1024 * 1024`, `MAX_ATTACHMENTS = 20`.
  - Accept: digest of `"abc"` equals `sha-256=ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=`; `.png` → null; `notes.md` → `text/plain`; invalid UTF-8 prefix → false.
  - Verify: `cd apps/web && npx vitest run tests/uploadFiles.test.ts`
  - Files: `src/lib/uploadFiles.ts`, `tests/uploadFiles.test.ts`

- [x] **T4 Upload API client and queue** (spec R3, remaining bullets)
  - `artifactsApi.upload(conversationId, file, { mediaType, digest, idempotencyKey })` in `services/api.ts`: `POST /conversations/{id}/artifacts`, raw `File` body, headers `Content-Type`, `Digest`, `Idempotency-Key`, `X-Artifact-Name`; returns `ArtifactSummary`.
  - In `stores/artifacts.ts` add `uploadFile(conversationId, file, key)` with a per-conversation in-flight cap of 2 (simple promise queue) and error-code → message mapping (`artifact_too_large`, `unsupported_artifact_type`, quota codes from `reserve_artifact`, archive `409`, `artifact_storage_unavailable`). On success, insert the summary into `byConversation`.
  - Accept: third concurrent call waits until one of the first two settles; headers asserted in test.
  - Verify: `cd apps/web && npx vitest run tests/artifactsUpload.test.ts`
  - Files: `services/api.ts`, `stores/artifacts.ts`, `tests/artifactsUpload.test.ts`

- [x] **T5 Attachment chips and send gating** (spec R4, R5)
  - `ChatInput.vue`: hidden `<input type="file" multiple :accept="UPLOAD_ACCEPT">` opened by the menu `upload-files` event; emit `upload` with the validated `File[]`; show client-side rejections inline (`role="alert"`).
  - New props: `attachments: Array<{ key: string; name: string; size: number; state: 'uploading'|'ready'|'failed'; artifactId?: string; error?: string }>`; new emits `remove-attachment(key)`, `retry-attachment(key)`.
  - Render chips in the existing chip row with `Icon` spinner / check / retry, and a remove button with `aria-label`.
  - Disable Send while any chip is `uploading`. On send with ready chips, emit `send` with `{ enableTools: true, artifactIds: [...] }`. Hide Upload while `replyContext`.
  - Accept: tests cover select → emit, chip states, remove, send gating, payload.
  - Verify: `cd apps/web && npx vitest run tests/ChatInput.test.ts`
  - Files: `ChatInput.vue`, `tests/ChatInput.test.ts`

- [x] **T6 ChatView and chat store wiring** (spec R3 conversation bootstrap, R5)
  - `stores/chat.ts` `sendMessage`/`submitMessage`: accept `options.artifactIds` and add `artifact_ids` to `TurnSubmitRequest` payload (add field to `types/index.ts`). Retries replay the same ids.
  - `ChatView.vue`: hold attachments per conversation id; on `upload`, ensure a conversation (`createAndOpenConversation('New Conversation')`), assign each file a `crypto.randomUUID()` key reused on retry, call `artifacts.uploadFile`, update chip state. Clear chips after a successful send and call `artifacts.loadConversation(id)`.
  - Accept: a store test asserts `artifact_ids` and `enable_tools: true` in the POST body.
  - Verify: `cd apps/web && npx vitest run tests/chat*.test.ts tests/ChatInput.test.ts && npm run typecheck`
  - Files: `stores/chat.ts`, `types/index.ts`, `views/ChatView.vue`, one chat store test file

- [ ] **T7 Full verification** (automated web typecheck, build, and 48/48 Vitest suites green; live stack manual check remaining)
  - `cd apps/web && npm run typecheck && npm run build && npm run test:run`
  - `cd apps/api && uv run python scripts/run_selected_tests.py --explain` (expect no API modules; backend untouched).
  - Manual, running stack: upload a `.md` file, send "summarize the attached file", confirm the answer uses file content and the file appears in the Files panel and workspace `uploads/`. Try a 9 MiB file, a `.png`, and a 21st file; confirm client-side rejection with no request in the network tab.
  - Update this plan's checkboxes with evidence.

## Risks

| Risk | Mitigation |
|---|---|
| Server allows only 2 incomplete uploads per conversation; parallel picks fail with 429/409 | Client queue capped at 2 (T4). |
| `enable_tools` forced on with attachments changes run mode | Spec Open Question 4; the auto-tools chip shows the state to the user. |
| Large `ChatInput.vue` (635 lines) deletion breaks unrelated behavior | T2 runs before new code; keep auto-tools tests green. |
| `pi-github` glyph missing in installed primeicons | `UIPrimitives.test.ts` fails in T1; fall back to `code`. |
| Users expect PDF/images | Client rejects with a clear message; widening is a separate spec. |
