export interface User {
  id: string
  username: string
  email: string
}

export interface AuthResponse {
  access_token: string
  token_type: string
  user: User
}

export interface LoginRequest {
  username: string
  password: string
}

export interface RegisterRequest {
  username: string
  email: string
  password: string
}

// How much the agent may do on its own for new tasks. The account owns this
// choice, so the browser reads it back rather than assuming one: a stored
// browser preference is never authority for what the account asked for.
export type AgentMode = 'auto' | 'copilot'

export interface AgentPreferences {
  agent_mode: AgentMode
  revision: number
}

// The save is a compare-and-swap against the revision this browser last saw:
// a stale copy is refused, not silently applied over a newer one.
export interface AgentPreferencesUpdate {
  agent_mode: AgentMode
  expected_revision: number
}

export interface MessageAttachment {
  id: string
  name: string
  media_type?: string
  size_bytes?: number
  status?: ArtifactSummary['status']
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  conversation_id: string | null
  created_at: string
  /** Durable run that created the message; absent on older conversation history. */
  run_id?: string | null
  attachments?: MessageAttachment[]
}

export interface Conversation {
  id: string
  project_id?: string
  project_name: string
  project_archived_at: string | null
  title: string
  created_at: string
  updated_at: string
  archived_at: string | null
}

// Durable run types
export interface Run {
  analysis?: AnalysisResumeSummary | null
  id: string
  conversation_id: string
  status: 'created' | 'queued' | 'running' | 'waiting_connector' | 'completed' | 'failed' | 'cancelled' | 'timed_out' | 'stale'
  created_at: string
  attempt: number
  kind?: 'chat' | 'tool'
  graph_version?: number
  // A run read states what it was pinned to and what it asked. Null means
  // "not recorded", never "the default".
  model?: RunModelSummary | null
  usage?: UsageSummary | null
  error?: ErrorSummary | null
  provider_attempts?: ProviderAttemptSummary[]
  operations?: ToolOperationSummary[]
  operations_next_cursor?: string | null
  connector_blocker?: ConnectorBlockerSummary | null
  // A run read shows the same plan and progress the task events showed.
  task?: TaskSummary | null
}

export interface RunCard {
  analysis?: AnalysisResumeSummary | null
  run_id: string
  kind: 'chat' | 'tool'
  graph_version: number
  status: string
  started_at: string | null
  ended_at: string | null
  // Provider-reported counts only. Null means nothing was reported — the card
  // says so, it never estimates.
  usage: UsageSummary | null
  error_code: string | null
  // Fixed copy for the failure, never a provider's own body.
  error_message: string | null
  model: RunModelSummary | null
  attempts: ProviderAttemptSummary[]
  operations: ToolOperationSummary[]
  operations_next_cursor: string | null
  connector_blocker?: ConnectorBlockerSummary | null
}

export interface ConnectorBlockerSummary {
  id: string
  request_id: string
  reason: string
  configuration_digest: string
  expires_at: string
  connector_kind: string
  connector_visibility: ConnectorVisibility
  connector_revision: number
  connector_id: string
}

export interface ComposerAttachment {
  key: string
  name: string
  size: number
  state: 'uploading' | 'ready' | 'failed'
  artifactId?: string
  error?: string
}

export interface TurnSubmitRequest {
  content: string
  client_request_id: string
  // The profile this turn answers with. Omitting it means "whatever this
  // installation considers default"; naming one is what makes the turn
  // reproducible. A browser never names an endpoint, adapter, or credential.
  provider_profile_id?: string | null
  fallback_profile_ids?: string[] | null
  // Automatic tool selection is an opt-in for this submitted turn. The
  // server resolves and pins the exact enabled capability versions.
  enable_tools?: boolean
  // The exact mode this send was made under, and the preference revision it
  // was made at. They travel together and stay in the pending payload, so a
  // retry of a lost response replays the mode that turn asked for rather than
  // whatever mode the account uses now. Omitting both lets the server capture
  // the account's current preference exactly once.
  agent_mode?: AgentMode | null
  agent_mode_revision?: number | null
  artifact_ids?: string[]
  connector_selections?: ConnectorSelections
}

export type ConnectorKind = 'brave' | 'tavily'
export type ManagedConnectorKind = ConnectorKind | 'aws'
export type ConnectorVisibility = 'global' | 'project'
export type ConnectorSelections = Partial<Record<ManagedConnectorKind, string>>

export interface ProjectSummary {
  id: string
  name: string
  archived_at: string | null
}

export type ArchiveListState = 'active' | 'archived'

export interface ConnectorUsage {
  id: string
  kind: ManagedConnectorKind
  visibility: ConnectorVisibility
  name: string
  status: 'configured' | 'disabled' | 'expired' | 'revoked' | 'unavailable'
  revision: number
  is_default: boolean
}

export interface ProjectConnectorDefault {
  service: ConnectorKind
  connector_id: string | null
  revision: number
}

export interface ProjectCapabilitySummary {
  id: string
  version: string
  manifest_digest: string
  input_schema: Record<string, unknown>
  output_schema: Record<string, unknown>
  effect: 'read_only_external' | 'read_only_local' | 'mutating_local'
  permitted: boolean
  required_connector_kinds: ManagedConnectorKind[]
  connector_readiness: Partial<Record<ManagedConnectorKind, 'ready' | 'required' | 'ambiguous' | 'unavailable'>>
  enabled?: boolean
  available?: boolean
  policy_enabled?: boolean
  deployment_restricted?: boolean
  unavailable_reason?:
    | 'disabled'
    | 'disabled_by_operator'
    | 'deployment_restricted'
    | 'missing_credentials'
    | 'runtime_unavailable'
    | 'connector_required'
    | 'connector_ambiguous'
    | 'target_required'
    | 'policy_unavailable'
    | null
}

export interface ToolPolicyEntry {
  id: string
  description: string
  enabled: boolean
  permitted: boolean
  deployment_restricted: boolean
  unavailable_reason: 'disabled_by_operator' | 'deployment_restricted' | null
}

export interface ToolPolicyResponse {
  revision: number
  tools: ToolPolicyEntry[]
  effective_ids: string[]
  deployment_ceiling_active: boolean
  deployment_ceiling_ids: string[] | null
  unknown_deployment_ids: string[]
  cutover_available: boolean
  legacy_cutover_at: string | null
}

export interface ConnectorRequestStatus {
  status: 'processing' | 'complete'
  result?: Record<string, unknown>
}

export type ConnectorSetupUnavailableReason =
  | 'installation_id_missing'
  | 'encryption_key_unavailable'
  | 'idempotency_key_unavailable'

export interface ConnectorSetupContext {
  can_manage_global: boolean
  credential_store_ready: boolean
  unavailable_reason: ConnectorSetupUnavailableReason | null
}

// What an installation offers. Deliberately contains no credential value,
// no name of a credential binding, and no full endpoint URL — only a
// destination label a person can recognise.
export interface ModelProfileItem {
  profile_id: string
  label: string
  adapter: string
  model: string
  destination_label: string | null
  capabilities: Record<string, unknown>
  available: boolean
  reason: string | null
  explanation: string
  allowed_fallback_profile_ids: string[]
}

export interface ModelProfileCatalog {
  default_profile_id: string
  profiles: ModelProfileItem[]
}

// What a run was pinned to. Null means "not recorded": a run from before
// profiles exists, and nothing is guessed for it.
export interface RunModelSummary {
  profile_id: string
  label: string
  adapter: string
  requested_model: string
  serving_context_tokens?: number | null
  actual_model: string | null
  destination_label: string | null
  serving_profile_id?: string | null
  serving_label?: string | null
  serving_adapter?: string | null
  serving_destination_label?: string | null
  fallback_profile_ids: string[]
  recorded: boolean
}

// Provider-reported counts only. Missing stays missing; nothing is estimated.
export interface UsageSummary {
  input_tokens: number | null
  output_tokens: number | null
  total_tokens: number | null
  cached_input_tokens: number | null
  reasoning_tokens: number | null
  source: string | null
}

export interface ErrorSummary {
  code: string
  message: string
  retry_after_seconds: number | null
}

// One bounded request a worker made for a run.
export interface ProviderAttemptSummary {
  ordinal: number
  profile_id: string
  adapter: string
  requested_model: string
  actual_model: string | null
  destination_label: string | null
  outcome: string
  error_code: string | null
  usage: UsageSummary | null
  started_at: string | null
  ended_at: string | null
}

export interface DurableEvent {
  id: string
  conversation_id: string
  run_id: string | null
  sequence: number
  type: string
  payload: Record<string, unknown>
  created_at: string
}

// The browser's view of a durable task. Every field states a fact the records
// already hold: the plan under review, what each step has durably done, and
// the one decision the run waits on. Nothing here names an operation, a call
// binding or a continuation - those stay in the ledgers the task indexes.
export interface TaskPlanStepView {
  id: string
  intent: string
  depends_on?: string[]
}

export interface TaskPlanView {
  revision: number
  review_digest: string
  steps: TaskPlanStepView[]
  created_at?: string | null
}

export interface TaskArtifactLink {
  id: string
  name?: string | null
  media_type: string
  status: 'ready' | 'unavailable' | 'deleting' | 'deleted'
}

export interface TaskStepView {
  id: string
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'interrupted' | 'uncertain' | 'verified' | 'skipped'
  attempt_count?: number
  evidence_refs?: string[]
  outputs?: TaskArtifactLink[]
}

export type TaskStatus =
  'unknown'
  | 'planned'
  | 'running'
  | 'waiting'
  | 'verification_pending'
  | 'completed'
  | 'blocked'
  | 'failed'
  | 'cancelled'

export type TaskDisposition =
  'none'
  | 'known_failure'
  | 'material_revision'
  | 'uncertain'
  | 'denied'
  | 'policy_revoked'
  | 'budget_exhausted'

export type RecoveryAction = 'abort' | 'repeat_step' | 'continue_next'

export interface TaskRecoveryView {
  plan_revision: number
  plan_digest: string
  step_id: string
  attempt: number
  explanation: string
  evidence_refs?: string[]
  unknowns?: string[]
  risks?: string[]
  blockers?: string[]
  eligible_actions?: RecoveryAction[]
  recommended_action?: RecoveryAction | null
  digest: string
}

export interface TaskPendingDecision {
  request_id: string
  kind: 'plan_confirmation' | 'clarification' | 'configuration' | 'recovery'
  plan_revision: number
  expected_digest?: string | null
  expires_at?: string | null
  // What the run asks, from the request event that parked it. The card keeps
  // it so a reader can answer in their own words.
  prompt?: string | null
  diagnosis?: TaskRecoveryView | null
}

export interface TaskResolvedDecision {
  request_id: string
  kind: 'plan_confirmation' | 'clarification' | 'configuration' | 'recovery' | null
  plan_revision: number
  state: 'confirmed' | 'rejected' | 'answered' | 'expired' | 'cancelled'
}

export interface TaskSummary {
  schema_version: 1
  run_id: string
  mode?: AgentMode
  revision?: number
  plan?: TaskPlanView | null
  status?: TaskStatus
  steps?: TaskStepView[]
  skipped_steps?: string[]
  verified_outputs?: TaskArtifactLink[]
  last_disposition?: TaskDisposition
  pending_decision?: TaskPendingDecision | null
}

export interface TaskDispositionView {
  stepId: string | null
  disposition: TaskDisposition
}

// The card the browser keeps for one task: the events and the snapshot both
// fold into it, so a reload lands the same story the stream already showed.
export interface TaskCardState {
  runId: string
  sequence: number
  currentRevision: number
  planRevisions: TaskPlanView[]
  progress: TaskSummary
  dispositions: TaskDispositionView[]
  pendingDecision: TaskPendingDecision | null
  resolvedDecisions: TaskResolvedDecision[]
  decisionError: string | null
  readOnly: boolean
  submitting?: boolean
}

// The v6 sibling card, keyed by the TASK id the durable lane names — the
// schema-1 lane above keys by run (chat.ts:838-842 folds schema-1 task
// views from run reads), but v6's identity is the task: origin and current
// run lineage stay exactly as the shared projection names them, never a
// run-guesswork linkage. progress IS the maintained TaskSummaryV2 the event
// envelopes and reload snapshots agree on field-for-field; the snapshot
// stays authoritative over the fold. pendingDecision keeps a pending-decision
// DISPLAY slot for presentation (17B3's): no maintained surface delivers a
// schema-2 pending-decision record yet, so the fold never fabricates one —
// waiting linkage reads progress.pending_decision_id, and a waiting session's
// blocker attaches here in the already-public SessionBlockerSummary words.
export interface TaskCardStateV2 {
  task_id: string
  origin_run_id: string
  current_run_id: string
  sequence: number
  currentRevision: number
  progress: TaskSummaryV2
  pendingDecision: TaskPendingDecision | SessionBlockerSummary | null
  decisionError: string | null
  readOnly: boolean
  submitting?: boolean
  // 19D: the card's OPEN decision binding — hydrates ONLY from the
  // authenticated snapshot read (task_decisions), never from an event's
  // pending id alone; a read naming nothing open re-binds to null.
  decisionBinding?: TaskDecisionBindingV2 | null
  // The applied v6 RESULT the door read back (TaskDecisionResultV2): the ONLY
  // place a grant_id is ever NAMED, so grant claims quote this record.
  lastResult?: TaskDecisionResultV2 | null
  // 19D fix 4 (Important 3): retryable UI STATE — the bounded coalescing burst
  // ended with the highest requested moment still beyond the attested cursor,
  // so the next qualifying event re-arms the authenticated read. Card-state
  // display only: never serialized into any payload, never an authority.
  decisionPendingRefresh?: boolean
}

// Every user response to a parked decision: bound to the exact request, the
// plan revision under review and the digest that review or diagnosis made.
export interface TaskDecisionCommand {
  client_request_id: string
  request_id: string
  plan_revision: number
  expected_digest: string
  action: 'confirm' | 'reject' | 'answer' | 'resume_configuration' | RecoveryAction
  answer?: string | null
}

// One dimension of the task's allowance ledger as the projection reports it:
// what's spent, what's promised, and the two limits the durable door enforces.
export interface AllowanceLine {
  dimension: string
  consumed: number
  reserved: number
  effective_limit: number
  hard_cap: number
}

// The browser's view of a v6 task, mirrored field-for-field from the ONE
// durable projection: identity, the plan revision under review, the
// disposition WORD the records hold, ledger counts, already-public links, and
// the one open decision. Nothing here names an operation, a fence or a grant
// ledger — those stay in the ledgers the task indexes.
export interface TaskSummaryV2 {
  schema_version: 2
  task_id: string
  origin_run_id: string
  current_run_id: string
  plan_revision: number
  // Read, never inferred: a succeeded run never makes a task `verified`.
  disposition: 'pending' | 'verified' | 'partial' | 'blocked' | 'stopped'
  step_count: number
  attempt_count: number
  cycle_count: number
  source_links: string[]
  report_links: string[]
  verified_outputs: ArtifactRef[]
  allowance_lines: AllowanceLine[]
  // The open schema-2 request's public request_id; absent when nothing waits.
  pending_decision_id?: string | null
}

// One v6 task-level decision command, mirrored as the HTTP boundary body
// (`TaskDecisionCommandV2Body` carries these same fields). It re-states the
// exact request, session, plan revision and digest the card showed, so a
// retry of a lost response re-sends the SAME ids rather than a new identity.
// The twelve actions are the maintained vocabulary; bounded text crosses only
// on `answer` and `provide_guidance`, the two actions the design admits text
// on — every other action carries none.
export interface TaskDecisionCommandV2 {
  schema_version: 2
  client_request_id: string
  request_id: string
  session_id: string
  epoch: number
  task_id: string
  originating_run_id: string
  plan_revision: number
  expected_digest: string
  allowance_revision: number
  action:
    | 'confirm'
    | 'reject'
    | 'answer'
    | 'resume_configuration'
    | 'abort'
    | 'repeat_step'
    | 'continue_next'
    | 'continue_execution'
    | 'authorize_repair_cycle'
    | 'continue_and_repair'
    | 'stop_task'
    | 'provide_guidance'
  answer?: string | null
}

// One persisted OPEN decision request, as the authenticated snapshot read
// reports it (events/schemas.py: `SnapshotResponse.task_decisions` values of
// `TaskDecisionBindingV2.request`, mirrored from v6_contracts.py:253).
// `expected_digest` is THIS command's binding — the digest the review or
// diagnosis made — never a checkpoint or receipt digest.
export interface TaskDecisionRequestV2 {
  schema_version: 2
  request_id: string
  task_id: string
  origin_run_id: string
  kind: string
  state: string
  plan_revision: number
  expected_digest: string
  expires_at: string
  prompt?: string | null
  diagnosis?: string | null
}

// The authenticated snapshot's decision BINDING for one v6 task (19D): the
// persisted OPEN request row read through the row's validated allowlist.
// `session_id`, `epoch` and `allowance_revision` cross ONLY from those three
// allowlist keys inside the row's payload (v6_projections.py's read whitelists
// `session_id`/`session_epoch`/`allowance_revision` and nothing else) — raw
// payloads, private allocation bodies and owner columns never cross. This is a
// READ: it mints no request and recomputes no authority.
export interface TaskDecisionBindingV2 {
  schema_version: 2
  request: TaskDecisionRequestV2
  session_id: string
  epoch: number
  allowance_revision: number
}

// Applying one v6 command, read back from the ledger: the ids the command
// carried, the successor run and grant the action authorized when it granted
// one, the ledger revision after grant minting (never a client number), and
// the task summary as the shared projection read it after the commit.
export interface TaskDecisionResultV2 {
  schema_version: 2
  request_id: string
  task_id: string
  originating_run_id: string
  resuming_run_id?: string | null
  grant_id?: string | null
  allowance_revision: number
  task: TaskSummaryV2
}

// One connector blocker in exactly the already-public blocker words — the same
// public shape the run card's connector blocker already carries.
export interface SessionBlockerSummary {
  id: string
  request_id: string
  reason: string
  configuration_digest: string
  expires_at: string
  connector_kind: string
  connector_visibility: string
  connector_revision: number
  connector_id: string
}

// The public session snapshot: identity, the status WORD, lineage, and the
// blocker when one waits. Words are read from the records — an `idle` session
// is not a completed conversation and nothing here guesses a status.
export interface SessionSummaryV1 {
  schema_version: 1
  session_id: string
  epoch: number
  status: 'idle' | 'executing' | 'waiting' | 'blocked' | 'archived'
  run_id?: string | null
  task_id?: string | null
  blocker?: SessionBlockerSummary | null
}

export interface Snapshot {
  conversation_id: string
  project_id?: string
  sequence: number
  events: DurableEvent[]
  runs?: SnapshotRun[]
  // A reload shows the same plan and progress the events already showed.
  tasks?: TaskSummary[]
  // The same bounded admission states the message events announced.
  inbox?: InboxMessageSummary[]
  artifacts?: ArtifactSummary[]
  artifacts_next_cursor?: string | null
  // Planning v2 reload surfaces: the API `SnapshotResponse` gained these two
  // nullable keys (events/schemas.py:334-335 — session is the conversation's
  // current session projected by the shared projection, task_summaries are
  // the v6 task reads keyed by TASK id, FastAPI serializing dict[UUID, …] as
  // a JSON object keyed by the UUID string). Every legacy key above stays
  // byte-identical; conversations without planning v2 rows read both NULL/
  // empty, so a legacy reload stays byte-identical (P5).
  session?: SessionSummaryV1 | null
  task_summaries?: Record<string, TaskSummaryV2>
  // 19D: the conversation's own OPEN v6 decision bindings, keyed by TASK id
  // (events/schemas.py: SnapshotResponse defaults the key empty, so legacy
  // snapshot reads stay byte-identical, P5). Each value is the persisted
  // request row read through its validated allowlist — never raw payload.
  task_decisions?: Record<string, TaskDecisionBindingV2>
}

// One durable message admission: which run or clarification owns it and what
// became of it. Status comes from the server; the browser never guesses one.
export interface InboxMessageSummary {
  message_id: string
  disposition: 'clarification' | 'queued' | null
  status: 'awaiting' | 'attached' | 'queued' | 'promoted' | 'failed'
  run_id?: string | null
  request_id?: string | null
  sequence: number
  error_code?: string | null
}

export interface MessageAdmissionResponse {
  message_id: string
  disposition: 'clarification' | 'queued' | null
  status: 'awaiting' | 'attached' | 'queued' | 'promoted' | 'failed'
  run_id?: string | null
  request_id?: string | null
}

export interface SnapshotRun {
  analysis?: AnalysisResumeSummary | null
  id: string
  status: Run['status']
  attempt: number
  started_at: string | null
  ended_at: string | null
  error_code: string | null
  kind?: 'chat' | 'tool'
  graph_version?: number
  model?: RunModelSummary | null
  usage?: UsageSummary | null
  error?: ErrorSummary | null
  provider_attempts?: ProviderAttemptSummary[]
  operations?: ToolOperationSummary[]
  operations_next_cursor?: string | null
  connector_blocker?: ConnectorBlockerSummary | null
}

export interface CapabilityRef {
  id: string
  version: string
  manifest_digest: string
}

export interface CapabilitySummary extends CapabilityRef {
  input_schema: Record<string, unknown>
  output_schema: Record<string, unknown>
  effect: 'read_only_external' | 'read_only_local' | 'mutating_local'
  enabled: boolean
  available: boolean
  unavailable_reason:
    | 'disabled'
    | 'disabled_by_operator'
    | 'deployment_restricted'
    | 'policy_unavailable'
    | 'missing_credentials'
    | 'runtime_unavailable'
    | null
  deployment_restricted?: boolean
  permitted?: boolean
  required_connector_kinds?: ManagedConnectorKind[]
  connector_readiness?: Partial<Record<ManagedConnectorKind, 'ready' | 'required' | 'ambiguous' | 'unavailable'>>
}

export interface ToolCommandRequest {
  client_request_id: string
  capability: CapabilityRef
  arguments: Record<string, unknown>
  connector_selections?: ConnectorSelections
}

export interface AnalysisResumeSummary {
  output_ids: string[]
  prior_run_id?: string | null
  retained_error_code?: string | null
}

export interface ResumeAnalysisRequest {
  mode: 'last_step' | 'from_beginning'
  client_request_id: string
}

export interface ResumeChatPythonRequest {
  mode: 'last_step' | 'from_beginning'
  client_request_id: string
}

export interface AwsBootstrapAuthInput {
  access_key_id: string
  secret_access_key: string
  session_token?: string | null
  expires_at?: string | null
}

export interface ProjectAwsConnectorCreate {
  name: string
  configuration: {
    schema_version: 1
    kind: 'aws'
    region: string
    expected_account_id: string
    basic_role_arn: string
  }
  auth: AwsBootstrapAuthInput
}

export interface EnvironmentSummary {
  id: string
  project_id: string
  name: string
  display_name: string
  created_at: string
}

export interface ResourceBindingSummary {
  resource_id: string
  uri: string
  display_name: string
  environment_id: string
  environment_name: string
  binding_id: string
  binding_revision: number
  connector_id: string
  connector_revision: number
  account_id: string
  region: string
  bucket_name: string
  bucket_arn: string
  expected_owner: string
  management_method: 'external' | 'unknown'
  state: 'active' | 'retired'
  created_at: string
}

export interface ResourceObservationSummary {
  id: string
  resource_id: string
  binding_id: string
  binding_revision: number
  run_id: string
  operation_id: string
  source: string
  retrieved_at: string
  measurement_at: string | null
  outcome: 'measured' | 'no_data' | 'partial' | 'failed'
  coverage: Record<string, unknown>
  evidence: { id: string; sha256: string; size_bytes: number; media_type: string } | null
  evidence_status: 'staging' | 'ready' | 'deleting' | 'deleted' | 'unavailable' | null
}

export interface ResourcePage {
  items: ResourceBindingSummary[]
  next_cursor: string | null
}

export interface ResourceObservationPage {
  items: ResourceObservationSummary[]
  next_cursor: string | null
}

// One artifact reference as the wire carries it: identity, digest, size, kind.
// The maintained contract the task summaries name their links by.
export interface ArtifactRef {
  id: string
  sha256: string
  size_bytes: number
  media_type: string
}

export interface ArtifactSummary {
  id: string
  sha256: string
  size_bytes: number
  media_type: string
  conversation_id: string
  project_id: string
  name: string
  source: string
  status: 'staging' | 'ready' | 'deleting' | 'deleted' | 'unavailable'
  created_at: string
  mutability: 'immutable' | 'mutable'
  // Normalized workspace-relative path of the snapshotted file, filled only
  // by the workspace registration door; null for every other artifact.
  workspace_path?: string | null
}

export interface SearchResultItem {
  title: string
  url: string
  snippet: string
  rank: number
}

export interface ToolFailureSummary {
  code: string
  message: string
}

export interface ToolAttemptSummary {
  id: string
  operation_id: string
  ordinal: number
  fence: number
  dispatch_started_at: string | null
  finished_at: string | null
  outcome: string
  error_code: string | null
}

// One durable Python report lane as the projection reports it — never stored,
// and `verified: false` means its links stay inert, never a download.
export interface PythonReportSummaryV1 {
  schema_version: 1
  report_id?: string | null
  operation_id: string
  status: string
  error_code?: string | null
  source_links: string[]
  report_links: string[]
  verified: boolean
}

// The SAME lane as the maintained projection now reports it
// (execution/projections.py:230 `PythonReportSummaryV2`): V2 adds the exit
// WORD and its completion CERTAINTY, and the projection's own validator keeps
// them in agreement — a lane whose envelope bytes never decoded keeps
// `exit_code: null` / `completion_observed: false` rather than inventing an
// exit. The event envelope (events/schemas.py:207) carries this exact shape,
// so an emitted outcome and a reloaded operation read agree field-for-field
// (spec P15).
export interface PythonReportSummaryV2 {
  schema_version: 2
  report_id?: string | null
  operation_id: string
  status: string
  error_code?: string | null
  source_links: string[]
  report_links: string[]
  verified: boolean
  completion_observed: boolean
  exit_code?: number | null
}

export interface ToolOperationSummary {
  id: string
  run_id: string
  conversation_id: string
  logical_call_id: string
  capability_id: string
  capability_version: string
  manifest_digest: string
  status: 'admitted' | 'dispatching' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'
  error_code: string | null
  error: ToolFailureSummary | null
  // Added with the owned operation summary; absent on legacy snapshots.
  query?: string | null
  profile_id?: string | null
  result: {
    operation_id?: string
    connector_id?: string
    connector_revision?: number
    catalog_digest?: string
    service?: string
    operation?: string
    sdk_version?: string
    operations?: Array<{
      service: string
      operation: string
      api_name: string
      supported: boolean
      unsupported_reason?: string | null
      parameter_schema?: Record<string, unknown> | null
    }>
    preview?: Record<string, unknown>
    preview_truncated?: boolean
    next_cursor?: string | null
    observed_at?: string
    query?: string
    items?: SearchResultItem[]
    truncated?: boolean
    resource_id?: string
    resource_binding_id?: string
    binding_revision?: number
    account_id?: string
    region?: string
    bucket_name?: string
    versioning_status?: 'enabled' | 'suspended' | 'not_enabled'
    mfa_delete_status?: 'enabled' | 'disabled' | 'not_reported'
    request_count?: number
    retrieved_at?: string
    outcome?: 'measured' | 'no_data' | 'partial'
    stale?: boolean
    measurement_at?: string | null
    reported_storage_subtotal_bytes?: number | null
    coverage?: Record<string, unknown>
    artifact?: { id: string; sha256: string; size_bytes: number; media_type: string }
    status?: 'ready'
    // The workspace file a register operated on, and the artifact it published:
    // the durable artifact id -> path link (WorkspaceRegisterArtifactResult).
    path?: string
    artifact_id?: string
    // The endpoints of a workspace move (WorkspaceMoveResult): the path an
    // artifact row carries follows them. `moved` is false only when src and
    // dst are the same path — a no-op that changes nothing.
    src_path?: string
    dst_path?: string
    moved?: boolean
    // The path a workspace delete removed (WorkspaceDeleteResult): every
    // mapping at that path, and under it when a directory, leaves the map.
    deleted?: boolean
    // Added with the general Python execution result; absent elsewhere.
    source?: { id: string; sha256: string; size_bytes: number; media_type: string }
    outputs?: Record<string, { id: string; sha256: string; size_bytes: number; media_type: string }>
    exit_code?: number
    stdout?: string
    stderr?: string
    diagnostic_excerpt?: string
    stderr_truncated?: boolean
    exception_type?: string | null
    exception_message?: string | null
    findings?: string[]
    role_arn?: string
    bucket_verified?: boolean
    checked_at?: string
  } | null
  // The python report lane for this operation, when the read carries one
  // (execution/reads.py sets python_report=project_python_report(…) on the
  // operation summary — the maintained projection is PythonReportSummaryV2,
  // execution/projections.py:230); absent on legacy snapshots and unreported
  // operations. The schema-2 outcome EVENT envelope (events/schemas.py:207)
  // carries this same shape, so the event fold and the operation read agree
  // field-for-field (spec P15).
  python_report?: PythonReportSummaryV2 | null
  artifacts: ArtifactSummary[]
  attempts: ToolAttemptSummary[]
  created_at: string | null
  updated_at: string | null
  finished_at: string | null
}

export interface OperationPage {
  items: ToolOperationSummary[]
  next_cursor: string | null
}

export interface ArtifactPage {
  items: ArtifactSummary[]
  next_cursor: string | null
}

export interface ConversationWorkspaceSummary {
  id: string
  conversation_id: string
  project_id: string
  schema_version: 1
  storage_id: string
  status: 'available' | 'unavailable' | 'deleted'
  created_at: string
  quota: {
    committed_bytes: number
    committed_count: number
    reserved_bytes: number
    reserved_count: number
    max_bytes: number
    max_count: number
  }
  // The tree's own bytes and file count, beside the artifact door's quota
  // ledger: the numbers a workspace write is checked against (review E7).
  fs_bytes: number
  fs_files: number
}

export interface ConversationWorkspacePage {
  workspace: ConversationWorkspaceSummary
  files: ArtifactPage
}

export interface WorkspaceFileRead {
  workspace_id: string
  artifact_id: string
  version_id: string
  sha256: string
  media_type: string
  size_bytes: number
  offset: number
  content: string
  next_offset: number | null
}

export interface WorkspaceTreeEntry {
  path: string
  name: string
  type: 'dir' | 'file' | 'symlink'
  size: number
}

export interface WorkspaceTreePage {
  path: string
  entries: WorkspaceTreeEntry[]
  truncated: boolean
  next_cursor: string | null
  // Entries the store's reserved-name and symlink filters skipped (review E7).
  hidden_entries: number
}

export interface WorkspaceFileSlice {
  path: string
  start_line: number
  end_line: number
  total_lines: number
  truncated: boolean
  sha256: string
  content: string
}

export interface WorkspaceRegisterArtifactRequest {
  path: string
  name?: string
  display_name?: string
  media_type?: string
  idempotency_key?: string
  request_key?: string
}
