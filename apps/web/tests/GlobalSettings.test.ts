import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import GlobalSettings from '@/components/settings/GlobalSettings.vue'
import { connectorsApi, toolPolicyApi } from '@/services/api'
import { useProjectsStore } from '@/stores/projects'

vi.mock('@/services/api', () => ({
  connectorsApi: {
    load: vi.fn(),
    listProjectConnectors: vi.fn(),
    getProjectDefault: vi.fn(),
    getProjectCapabilities: vi.fn(),
    getSetupContext: vi.fn(),
    listGlobalConnectors: vi.fn(),
  },
  toolPolicyApi: {
    get: vi.fn(),
    set: vi.fn(),
    cutover: vi.fn(),
  },
}))

const connectorRequests = vi.mocked(connectorsApi)
const policyRequests = vi.mocked(toolPolicyApi)
const unmounts: Array<() => void> = []

function response(revision = 4, overrides: Record<string, unknown> = {}) {
  return {
    revision,
    tools: [{
      id: 'brave_web_search',
      description: 'Search the web with Brave.',
      enabled: true,
      permitted: true,
      deployment_restricted: false,
      unavailable_reason: null,
    }],
    effective_ids: ['brave_web_search'],
    deployment_ceiling_active: false,
    deployment_ceiling_ids: null,
    unknown_deployment_ids: [],
    cutover_available: false,
    legacy_cutover_at: null,
    ...overrides,
  }
}

async function mountSettings() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const projects = useProjectsStore(pinia)
  projects.projects = [{ id: 'project-a', name: 'Production' }]
  projects.currentProjectId = 'project-a'
  const wrapper = mount(GlobalSettings, {
    global: {
      plugins: [pinia],
      stubs: { RouterLink: { template: '<a><slot /></a>' } },
    },
  })
  unmounts.push(() => wrapper.unmount())
  await flushPromises()
  return { wrapper, projects }
}

describe('GlobalSettings tool availability', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    policyRequests.get.mockResolvedValue({ data: response() } as never)
    policyRequests.set.mockResolvedValue({ data: response(5, { effective_ids: [] }) } as never)
    policyRequests.cutover.mockResolvedValue({
      data: response(5, {
        deployment_ceiling_active: true,
        cutover_available: false,
        legacy_cutover_at: '2026-10-23T12:00:00Z',
      }),
    } as never)
    connectorRequests.listProjectConnectors.mockResolvedValue({ data: [] } as never)
    connectorRequests.getProjectDefault.mockImplementation(async (_projectId, service) => ({
      data: { service, connector_id: null, revision: 0 },
    } as never))
    connectorRequests.getProjectCapabilities.mockResolvedValue({ data: [] } as never)
  })

  afterEach(() => {
    for (const unmount of unmounts.splice(0)) unmount()
    vi.clearAllMocks()
  })

  it('shows revisioned tool controls and refreshes project eligibility after a change', async () => {
    const { wrapper } = await mountSettings()

    const toggle = wrapper.get('[data-testid="tool-policy-toggle-brave_web_search"]')
    expect((toggle.element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.text()).toContain('Brave Search')

    await toggle.setValue(false)
    await flushPromises()

    expect(policyRequests.set).toHaveBeenCalledWith('brave_web_search', {
      enabled: false,
      expected_revision: 4,
    })
    expect(connectorRequests.getProjectCapabilities).toHaveBeenCalledWith('project-a')
  })

  it('exposes AWS catalog discovery and reads as one broad read-only setting', async () => {
    policyRequests.get.mockResolvedValue({
      data: response(7, {
        tools: [
          ...response().tools,
          {
            id: 'aws_read_catalog', description: 'Discover available AWS resources.',
            enabled: true, permitted: true, deployment_restricted: false, unavailable_reason: null,
          },
          {
            id: 'aws_read', description: 'Perform supported AWS read operations.',
            enabled: true, permitted: true, deployment_restricted: false, unavailable_reason: null,
          },
        ],
      }),
    } as never)
    policyRequests.set
      .mockResolvedValueOnce({ data: response(8, {
        tools: [
          ...response().tools,
          { id: 'aws_read_catalog', description: 'Discover available AWS resources.', enabled: false, permitted: true, deployment_restricted: false, unavailable_reason: 'disabled_by_operator' },
          { id: 'aws_read', description: 'Perform supported AWS read operations.', enabled: true, permitted: true, deployment_restricted: false, unavailable_reason: null },
        ],
      }) } as never)
      .mockResolvedValueOnce({ data: response(9, {
        tools: [
          ...response().tools,
          { id: 'aws_read_catalog', description: 'Discover available AWS resources.', enabled: false, permitted: true, deployment_restricted: false, unavailable_reason: 'disabled_by_operator' },
          { id: 'aws_read', description: 'Perform supported AWS read operations.', enabled: false, permitted: true, deployment_restricted: false, unavailable_reason: 'disabled_by_operator' },
        ],
      }) } as never)

    const { wrapper } = await mountSettings()
    expect(wrapper.findAll('[data-testid="aws-read-policy-group"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="tool-policy-toggle-aws_read_catalog"]').exists()).toBe(false)
    const toggle = wrapper.get('[data-testid="tool-policy-toggle-aws_read"]')
    expect((toggle.element as HTMLInputElement).checked).toBe(true)

    await toggle.setValue(false)
    await flushPromises()

    expect(policyRequests.set).toHaveBeenNthCalledWith(1, 'aws_read_catalog', {
      enabled: false,
      expected_revision: 7,
    })
    expect(policyRequests.set).toHaveBeenNthCalledWith(2, 'aws_read', {
      enabled: false,
      expected_revision: 8,
    })
    expect(connectorRequests.getProjectCapabilities).toHaveBeenCalledWith('project-a')
  })

  it('hides installation controls from a non-operator', async () => {
    policyRequests.get.mockRejectedValue({ response: { status: 403 } })
    const { wrapper } = await mountSettings()

    expect(wrapper.text()).toContain('Only the installation operator can manage built-in tool availability.')
    expect(wrapper.find('[data-testid="tool-policy-toggle-brave_web_search"]').exists()).toBe(false)
  })

  it('explains deployment restrictions and previews the legacy allowlist before cutover', async () => {
    policyRequests.get.mockResolvedValue({
      data: response(12, {
        deployment_ceiling_active: true,
        deployment_ceiling_ids: ['brave_web_search'],
        unknown_deployment_ids: ['unknown_tool'],
        cutover_available: true,
        tools: [
          response().tools[0],
          {
            id: 'tavily_web_search',
            description: 'Search the web with Tavily.',
            enabled: true,
            permitted: false,
            deployment_restricted: true,
            unavailable_reason: 'deployment_restricted',
          },
        ],
      }),
    } as never)
    const { wrapper } = await mountSettings()

    expect(wrapper.text()).toContain('This tool is blocked by TOOL_ENABLED_IDS.')
    expect(wrapper.text()).toContain('Brave Search')
    expect(wrapper.text()).toContain('unknown_tool')
    await wrapper.get('[data-testid="tool-policy-cutover"]').trigger('click')
    await flushPromises()
    expect(policyRequests.cutover).toHaveBeenCalledWith({ expected_revision: 12 })
    expect(wrapper.text()).toContain('Remove TOOL_ENABLED_IDS from the API and worker environments')
  })

  it('refreshes the shared policy when the browser window regains focus', async () => {
    const { wrapper } = await mountSettings()
    policyRequests.get.mockResolvedValue({ data: response(5) } as never)

    window.dispatchEvent(new Event('focus'))
    await flushPromises()

    expect(policyRequests.get).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('groups workspace read and write tools into read-only and write policy toggles', async () => {
    const readIds = ['workspace_read']
    const writeIds = ['workspace_fs', 'workspace_write_file', 'workspace_edit_file', 'workspace_register_artifact']
    const makeTools = (enabledReads: boolean, enabledWrites: boolean) => [
      ...response().tools,
      ...readIds.map((id) => ({
        id,
        description: `Read tool ${id}`,
        enabled: enabledReads,
        permitted: true,
        deployment_restricted: false,
        unavailable_reason: enabledReads ? null : 'disabled_by_operator',
      })),
      ...writeIds.map((id) => ({
        id,
        description: `Write tool ${id}`,
        enabled: enabledWrites,
        permitted: true,
        deployment_restricted: false,
        unavailable_reason: enabledWrites ? null : 'disabled_by_operator',
      })),
    ]

    policyRequests.get.mockResolvedValue({
      data: response(20, {
        tools: makeTools(true, false),
        effective_ids: ['brave_web_search', ...readIds],
        deployment_ceiling_active: true,
        deployment_ceiling_ids: ['brave_web_search', ...readIds],
      }),
    } as never)

    let rev = 20
    let readEnabled = true
    let writeEnabled = false
    policyRequests.set.mockImplementation(async (id, payload) => {
      rev += 1
      if (readIds.includes(id)) readEnabled = payload.enabled
      if (writeIds.includes(id)) writeEnabled = payload.enabled
      return { data: response(rev, { tools: makeTools(readEnabled, writeEnabled) }) } as never
    })

    const { wrapper } = await mountSettings()
    expect(wrapper.findAll('[data-testid="workspace-read-policy-group"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="workspace-write-policy-group"]')).toHaveLength(1)
    for (const id of [...readIds, ...writeIds]) {
      // Grouped tools never render an individual toggle. The read group's own
      // toggle testid (tool-policy-toggle-workspace_read) now coincides with
      // the merged workspace_read capability id, so that one id legitimately
      // matches the GROUP toggle and nothing else.
      const toggles = wrapper.findAll(`[data-testid="tool-policy-toggle-${id}"]`)
      expect(toggles).toHaveLength(id === 'workspace_read' ? 1 : 0)
      if (toggles.length === 1) {
        expect(toggles[0].element.closest('li')?.getAttribute('data-testid')).toBe(
          'workspace-read-policy-group',
        )
      }
    }

    const readToggle = wrapper.get('[data-testid="tool-policy-toggle-workspace_read"]')
    const writeToggle = wrapper.get('[data-testid="tool-policy-toggle-workspace_write"]')
    expect((readToggle.element as HTMLInputElement).checked).toBe(true)
    expect((writeToggle.element as HTMLInputElement).checked).toBe(false)
    expect(wrapper.text()).toContain('Workspace read-only access')
    expect(wrapper.text()).toContain('Workspace write access')
    // The deployment ceiling lists the merged read capability by its label.
    expect(wrapper.text()).toContain('Workspace read tools')

    await writeToggle.setValue(true)
    await flushPromises()
    expect(policyRequests.set).toHaveBeenCalledTimes(writeIds.length)
    writeIds.forEach((id, idx) => {
      expect(policyRequests.set).toHaveBeenNthCalledWith(idx + 1, id, {
        enabled: true,
        expected_revision: 20 + idx,
      })
    })

    policyRequests.set.mockClear()
    await readToggle.setValue(false)
    await flushPromises()
    expect(policyRequests.set).toHaveBeenCalledTimes(readIds.length)
    readIds.forEach((id, idx) => {
      expect(policyRequests.set).toHaveBeenNthCalledWith(idx + 1, id, {
        enabled: false,
        expected_revision: 20 + writeIds.length + idx,
      })
    })
  })

  it('applies every tool in a group when one write fails', async () => {
    const writeIds = [
      'workspace_fs',
      'workspace_write_file',
      'workspace_edit_file',
      'workspace_register_artifact',
    ]
    const writeTools = writeIds.map((id) => ({
      id,
      description: `Write tool ${id}`,
      enabled: true,
      permitted: true,
      deployment_restricted: false,
      unavailable_reason: null,
    }))
    policyRequests.get.mockResolvedValue({
      data: response(30, { tools: [...response().tools, ...writeTools] }) as never,
    } as never)
    let revision = 30
    policyRequests.set.mockImplementation(async (id: string) => {
      if (id === 'workspace_write_file') return Promise.reject({ response: { status: 503 } })
      revision += 1
      return { data: response(revision) } as never
    })

    const { wrapper } = await mountSettings()
    await wrapper.get('[data-testid="tool-policy-toggle-workspace_write"]').setValue(false)
    await flushPromises()

    // The failed write must not cut the group short: every tool gets its request,
    // and the context reload still runs so the panel reflects what the API stored.
    expect(policyRequests.set).toHaveBeenCalledTimes(writeIds.length)
    const expectedRevisions = [30, 31, 31, 32]
    writeIds.forEach((id, idx) => {
      expect(policyRequests.set).toHaveBeenNthCalledWith(idx + 1, id, {
        enabled: false,
        expected_revision: expectedRevisions[idx],
      })
    })
    expect(connectorRequests.getProjectCapabilities).toHaveBeenCalledWith('project-a')
  })
})
