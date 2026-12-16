import axios from 'axios'
import { generateRequestId } from '@/lib/requestId'
import { encodeArtifactName, type UploadMediaType } from '@/lib/uploadFiles'
import type {
  ArtifactPage,
  ArtifactSummary,
  ArchiveListState,
  AuthResponse,
  AgentPreferences,
  AgentPreferencesUpdate,
  CapabilitySummary,
  ConnectorKind,
  ConnectorRequestStatus,
  ConnectorSetupContext,
  ConnectorUsage,
  EnvironmentSummary,
  ConversationWorkspacePage,
  Conversation,
  OperationPage,
  Run,
  Snapshot,
  TaskDecisionCommandV2,
  TaskDecisionResultV2,
  ToolCommandRequest,
  ToolPolicyResponse,
  TurnSubmitRequest,
  ModelProfileCatalog,
  ProjectCapabilitySummary,
  ProjectConnectorDefault,
  ProjectSummary,
  ProjectAwsConnectorCreate,
  ResourceObservationPage,
  ResourcePage,
  WorkspaceFileRead,
  WorkspaceFileSlice,
  WorkspaceRegisterArtifactRequest,
  WorkspaceTreePage,
} from '@/types'

const api = axios.create({
  baseURL: '/api',
  headers: {
    'Content-Type': 'application/json',
  },
})

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('access_token')
    }
    return Promise.reject(error)
  },
)

export const authApi = {
  login: (username: string, password: string): Promise<{ data: AuthResponse }> =>
    api.post('/auth/login', { username, password }),

  register: (
    username: string,
    email: string,
    password: string,
  ): Promise<{ data: AuthResponse }> =>
    api.post('/auth/register', { username, email, password }),

  logout: (): Promise<void> => api.post('/auth/logout'),
}

// The account's own execution mode: read it, and change it against the
// revision this browser last saw.
export const preferencesApi = {
  get: (): Promise<{ data: AgentPreferences }> => api.get('/auth/preferences'),

  update: (payload: AgentPreferencesUpdate): Promise<{ data: AgentPreferences }> =>
    api.patch('/auth/preferences', payload),
}

export const projectsApi = {
  list: (state: ArchiveListState = 'active'): Promise<{ data: ProjectSummary[] }> =>
    api.get('/projects', { params: { state } }),

  create: (payload: { name: string }): Promise<{ data: ProjectSummary }> =>
    api.post('/projects', payload),

  get: (projectId: string): Promise<{ data: ProjectSummary }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}`),

  rename: (projectId: string, payload: { name: string }): Promise<{ data: ProjectSummary }> =>
    api.patch(`/projects/${encodeURIComponent(projectId)}`, payload),

  archive: (projectId: string): Promise<{ data: ProjectSummary }> =>
    api.post(`/projects/${encodeURIComponent(projectId)}/archive`),

  restore: (projectId: string): Promise<{ data: ProjectSummary }> =>
    api.post(`/projects/${encodeURIComponent(projectId)}/restore`),
}

export const conversationsApi = {
  list: (state: ArchiveListState = 'active'): Promise<{ data: Conversation[] }> =>
    api.get('/workspace/conversations', { params: { state } }),

  get: (conversationId: string): Promise<{ data: Conversation }> =>
    api.get(`/conversations/${encodeURIComponent(conversationId)}`),

  archive: (conversationId: string): Promise<{ data: Conversation }> =>
    api.post(`/conversations/${encodeURIComponent(conversationId)}/archive`),

  restore: (conversationId: string): Promise<{ data: Conversation }> =>
    api.post(`/conversations/${encodeURIComponent(conversationId)}/restore`),
}

// Durable run commands
export const runsApi = {
  resumeAnalysis: (
    runId: string,
    payload: import('@/types').ResumeAnalysisRequest,
  ): Promise<{ data: Run }> => api.post(`/runs/${encodeURIComponent(runId)}/resume-analysis`, payload),
  resumeChatPython: (
    runId: string,
    payload: import('@/types').ResumeChatPythonRequest,
  ): Promise<{ data: Run }> => api.post(`/runs/${encodeURIComponent(runId)}/resume-chat-python`, payload),
  submitTurn: (
    conversationId: string,
    request: TurnSubmitRequest,
  ): Promise<{ data: Run }> =>
    api.post(`/runs/${conversationId}/turns`, request),

  // One message through the durable inbox: it joins an open clarification or
  // queues behind the active run. The response says which, and the browser
  // repeats it instead of deciding locally.
  submitMessage: (
    conversationId: string,
    request: TurnSubmitRequest,
  ): Promise<{ data: import('@/types').MessageAdmissionResponse }> =>
    api.post(`/runs/${encodeURIComponent(conversationId)}/messages`, request),

  cancelRun: (runId: string): Promise<{ data: Run }> =>
    api.post(`/runs/${runId}/cancel`, {}),

  resumeConnector: (
    runId: string,
    payload: { blocker_id: string; request_id: string; expected_configuration_digest: string },
  ): Promise<{ data: Run }> =>
    api.post(`/runs/${encodeURIComponent(runId)}/resume-connector`, payload),

  dismissConnector: (
    runId: string,
    payload: { blocker_id: string },
  ): Promise<{ data: Run }> =>
    api.post(`/runs/${encodeURIComponent(runId)}/dismiss-connector`, payload),

  getSnapshot: (conversationId: string): Promise<{ data: Snapshot }> =>
    api.get(`/conversations/${encodeURIComponent(conversationId)}/snapshot`),

  getRun: (runId: string): Promise<{ data: Run }> =>
    api.get(`/runs/${runId}`),

  submitTool: (
    conversationId: string,
    request: ToolCommandRequest,
  ): Promise<{ data: Run }> => api.post(`/runs/${conversationId}/tools`, request),

  getOperations: (
    runId: string,
    params: { limit?: number; cursor?: string } = {},
  ): Promise<{ data: OperationPage }> => api.get(`/runs/${runId}/operations`, { params }),
}

// The one door every user response to a parked task decision takes: the
// command carries the exact request, revision and digest the card showed, and
// a lost response re-asks the same command rather than inventing a new one.
export const taskDecisionApi = {
  submit: (
    runId: string,
    command: import('@/types').TaskDecisionCommand,
  ): Promise<{ data: { current_revision?: number; status?: string } }> =>
    api.post(`/runs/${encodeURIComponent(runId)}/task-decisions`, command),
}

// The v6 door, mirroring the maintained task-scoped route: the command names
// its own request ids, so a retry of a lost response re-asks with the SAME
// ones. This side never mints an identity and never rewrites the command;
// submission order stays the caller's.
export const taskDecisionV2Api = {
  submit: (
    taskId: string,
    command: import('@/types').TaskDecisionCommandV2,
  ): Promise<{ data: import('@/types').TaskDecisionResultV2 }> =>
    api.post(`/tasks/${encodeURIComponent(taskId)}/decisions`, command),
}

// Thin promise over the door, for the composer: same command in, same result
// out, request identity exactly as the caller carried it.
export const submitTaskDecisionV2 = (
  taskId: string,
  command: TaskDecisionCommandV2,
): Promise<TaskDecisionResultV2> =>
  taskDecisionV2Api.submit(taskId, command).then((response) => response.data)

// The installation's own model profiles: what may be selected, and nothing
// secret. A browser names a profile and never an endpoint, adapter, or
// credential.
export const modelProfilesApi = {
  list: (): Promise<{ data: ModelProfileCatalog }> => api.get('/model-profiles'),
}

export const capabilitiesApi = {
  list: (): Promise<{ data: CapabilitySummary[] }> => api.get('/capabilities'),
}

export const toolPolicyApi = {
  get: (): Promise<{ data: ToolPolicyResponse }> => api.get('/global-tool-policy'),

  set: (
    capabilityId: string,
    payload: { enabled: boolean; expected_revision: number },
  ): Promise<{ data: ToolPolicyResponse }> =>
    api.put(`/global-tool-policy/${encodeURIComponent(capabilityId)}`, payload),

  cutover: (
    payload: { expected_revision: number },
  ): Promise<{ data: ToolPolicyResponse }> =>
    api.post('/global-tool-policy/cutover', payload),
}

export const connectorsApi = {
  getSetupContext: (): Promise<{ data: ConnectorSetupContext }> =>
    api.get('/connectors/setup-context'),

  listProjectConnectors: (
    projectId: string,
    service?: ConnectorKind,
  ): Promise<{ data: ConnectorUsage[] }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/connectors`, {
      params: service ? { service } : undefined,
    }),

  getProjectConnector: (projectId: string, connectorId: string) =>
    api.get(`/projects/${encodeURIComponent(projectId)}/connectors/${encodeURIComponent(connectorId)}`),

  createProjectAwsConnector: (
    projectId: string,
    requestId: string,
    payload: ProjectAwsConnectorCreate,
  ) => api.post(`/projects/${encodeURIComponent(projectId)}/aws-connectors`, payload, {
    headers: { 'Idempotency-Key': requestId },
  }),

  replaceProjectAwsCredential: (
    projectId: string,
    connectorId: string,
    requestId: string,
    payload: { expected_revision: number; auth: ProjectAwsConnectorCreate['auth'] },
  ) => api.post(
    `/projects/${encodeURIComponent(projectId)}/connectors/${encodeURIComponent(connectorId)}/aws-credentials`,
    payload,
    { headers: { 'Idempotency-Key': requestId } },
  ),

  getProjectDefault: (
    projectId: string,
    service: ConnectorKind,
  ): Promise<{ data: ProjectConnectorDefault }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/connector-defaults/${service}`),

  setProjectDefault: (
    projectId: string,
    service: ConnectorKind,
    payload: { expected_revision: number; connector_id: string | null },
  ): Promise<{ data: ProjectConnectorDefault }> =>
    api.put(
      `/projects/${encodeURIComponent(projectId)}/connector-defaults/${service}`,
      payload,
      { headers: { 'Idempotency-Key': generateRequestId() } },
    ),

  getProjectCapabilities: (
    projectId: string,
  ): Promise<{ data: ProjectCapabilitySummary[] }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/capabilities`),

  createProjectConnector: (
    projectId: string,
    requestId: string,
    payload: { kind: ConnectorKind; name: string; configuration: Record<string, unknown>; api_key: string },
  ) => api.post(`/projects/${encodeURIComponent(projectId)}/connectors`, payload, {
    headers: { 'Idempotency-Key': requestId },
  }),

  updateProjectConnector: (
    projectId: string,
    connectorId: string,
    requestId: string,
    payload: { expected_revision: number; enabled?: boolean; revoke?: boolean; name?: string },
  ) => api.patch(
    `/projects/${encodeURIComponent(projectId)}/connectors/${encodeURIComponent(connectorId)}`,
    payload,
    { headers: { 'Idempotency-Key': requestId } },
  ),

  checkProjectConnector: (
    projectId: string,
    connectorId: string,
  ): Promise<{ data: { status: 'valid' | 'invalid' | 'unavailable'; message: string; revision: number } }> =>
    api.post(`/projects/${encodeURIComponent(projectId)}/connectors/${encodeURIComponent(connectorId)}/check`, {}),

  replaceProjectCredential: (
    projectId: string,
    connectorId: string,
    requestId: string,
    payload: { expected_revision: number; api_key: string },
  ) => api.post(
    `/projects/${encodeURIComponent(projectId)}/connectors/${encodeURIComponent(connectorId)}/credentials`,
    payload,
    { headers: { 'Idempotency-Key': requestId } },
  ),

  projectRequestStatus: (
    projectId: string,
    requestId: string,
  ): Promise<{ data: ConnectorRequestStatus }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/connector-requests/${encodeURIComponent(requestId)}`),

  listGlobalConnectors: (): Promise<{ data: ConnectorUsage[] }> => api.get('/global-connectors'),

  createGlobalConnector: (
    requestId: string,
    payload: { kind: ConnectorKind; name: string; configuration: Record<string, unknown>; api_key: string },
  ) => api.post('/global-connectors', payload, { headers: { 'Idempotency-Key': requestId } }),

  updateGlobalConnector: (
    connectorId: string,
    requestId: string,
    payload: { expected_revision: number; enabled?: boolean; revoke?: boolean; name?: string },
  ) => api.patch(`/global-connectors/${encodeURIComponent(connectorId)}`, payload, {
    headers: { 'Idempotency-Key': requestId },
  }),

  checkGlobalConnector: (
    connectorId: string,
  ): Promise<{ data: { status: 'valid' | 'invalid' | 'unavailable'; message: string; revision: number } }> =>
    api.post(`/global-connectors/${encodeURIComponent(connectorId)}/check`, {}),

  replaceGlobalCredential: (
    connectorId: string,
    requestId: string,
    payload: { expected_revision: number; api_key: string },
  ) => api.post(
    `/global-connectors/${encodeURIComponent(connectorId)}/credentials`,
    payload,
    { headers: { 'Idempotency-Key': requestId } },
  ),

  globalRequestStatus: (requestId: string): Promise<{ data: ConnectorRequestStatus }> =>
    api.get(`/global-connectors/requests/${encodeURIComponent(requestId)}`),
}

export const artifactsApi = {
  upload: (
    conversationId: string,
    body: Blob | ArrayBuffer,
    options: {
      mediaType: UploadMediaType
      digest: string
      idempotencyKey: string
      name: string
    },
  ): Promise<{ data: ArtifactSummary }> =>
    api.post(`/conversations/${encodeURIComponent(conversationId)}/artifacts`, body, {
      headers: {
        'Content-Type': options.mediaType,
        Digest: options.digest,
        'Idempotency-Key': options.idempotencyKey,
        'X-Artifact-Name': encodeArtifactName(options.name),
      },
    }),

  list: (
    conversationId: string,
    params: { limit?: number; cursor?: string } = {},
  ): Promise<{ data: ArtifactPage }> =>
    api.get(`/conversations/${conversationId}/artifacts`, { params }),

  download: (artifactId: string): Promise<{ data: Blob }> =>
    api.get(`/artifacts/${artifactId}/content`, { responseType: 'blob' }),

  delete: (artifactId: string): Promise<{ data: ArtifactSummary }> =>
    api.delete(`/artifacts/${artifactId}`),
}

export const resourcesApi = {
  listEnvironments: (projectId: string): Promise<{ data: EnvironmentSummary[] }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/environments`),

  listBindings: (projectId: string): Promise<{ data: ResourcePage }> =>
    api.get(`/projects/${encodeURIComponent(projectId)}/resources`),

  listObservations: (
    projectId: string,
    resourceId: string,
  ): Promise<{ data: ResourceObservationPage }> =>
    api.get(
      `/projects/${encodeURIComponent(projectId)}/resources/${encodeURIComponent(resourceId)}/observations`,
    ),
}

export const workspaceApi = {
  get: (
    conversationId: string,
    params: { limit?: number; cursor?: string } = {},
  ): Promise<{ data: ConversationWorkspacePage }> =>
    api.get(`/conversations/${conversationId}/workspace`, { params }),

  readFile: (
    conversationId: string,
    artifactId: string,
    params: { offset?: number; max_bytes?: number } = {},
  ): Promise<{ data: WorkspaceFileRead }> =>
    api.get(`/conversations/${conversationId}/workspace/files/${artifactId}`, { params }),

  getTree: (
    conversationId: string,
    params: { path?: string; depth?: number; limit?: number; cursor?: string } = {},
  ): Promise<{ data: WorkspaceTreePage }> =>
    api.get(`/conversations/${encodeURIComponent(conversationId)}/workspace/tree`, { params }),

  readSlice: (
    conversationId: string,
    params: { path: string; start_line?: number; max_lines?: number; max_bytes?: number },
  ): Promise<{ data: WorkspaceFileSlice }> =>
    api.get(`/conversations/${encodeURIComponent(conversationId)}/workspace/file`, { params }),

  downloadPath: (
    conversationId: string,
    path: string,
  ): Promise<{ data: Blob }> =>
    api.get(`/conversations/${encodeURIComponent(conversationId)}/workspace/download`, {
      params: { path },
      responseType: 'blob',
    }),

  registerArtifact: (
    conversationId: string,
    body: WorkspaceRegisterArtifactRequest,
  ): Promise<{ data: ArtifactSummary }> => {
    const payload: {
      path: string
      display_name?: string
      media_type?: string
      request_key?: string
    } = {
      path: body.path,
    }
    const displayName = body.display_name ?? body.name
    if (displayName) payload.display_name = displayName
    if (body.media_type) payload.media_type = body.media_type
    if (body.request_key) payload.request_key = body.request_key
    const idempotencyKey = body.idempotency_key ?? body.request_key
    return api.post(
      `/conversations/${encodeURIComponent(conversationId)}/workspace/files/register`,
      payload,
      idempotencyKey ? { headers: { 'Idempotency-Key': idempotencyKey } } : undefined,
    )
  },
}

export default api
