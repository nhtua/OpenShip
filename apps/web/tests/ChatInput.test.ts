import { nextTick } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import ChatInput from '@/components/chat/ChatInput.vue'
import { modelProfileCatalog } from './helpers/chatFixtures'
import type { CapabilitySummary, ModelProfileItem } from '@/types'

const capabilities: CapabilitySummary[] = [
  {
    id: 'brave_web_search', version: '1.0.0', manifest_digest: 'a'.repeat(64),
    input_schema: {}, output_schema: {}, effect: 'read_only_external', enabled: true,
    available: true, unavailable_reason: null,
  },
]

function mountInput() {
  return mount(ChatInput, {
    props: {
      profiles: modelProfileCatalog.profiles,
      defaultProfileId: 'primary-fixture',
      selectedProfileId: null,
      fallbackIds: [],
      catalogError: null,
      selectionDisabled: false,
      capabilities,
      submissionError: null,
    },
  })
}

const toolCapableProfiles: ModelProfileItem[] = modelProfileCatalog.profiles.map((profile) => ({
  ...profile,
  capabilities: { ...profile.capabilities, tool_calls: profile.profile_id === 'primary-fixture' },
}))

const awsStorage: CapabilitySummary = {
  id: 'aws_s3_bucket_storage', version: '1.0.0', manifest_digest: 'd'.repeat(64),
  input_schema: {}, output_schema: {}, effect: 'read_only_external', enabled: true,
  available: true, unavailable_reason: null, required_connector_kinds: ['aws'],
  connector_readiness: { aws: 'ready' },
}

const awsMetadata: CapabilitySummary = {
  ...awsStorage,
  id: 'aws_s3_bucket_metadata',
  manifest_digest: 'e'.repeat(64),
}

const awsConnector = {
  id: 'aws-1', kind: 'aws', visibility: 'project', name: 'Read only account',
  status: 'configured', revision: 1, is_default: false,
}

describe('ChatInput', () => {
  it('shows keyboard instructions in the placeholder only at desktop widths', async () => {
    const matchMedia = vi.spyOn(window, 'matchMedia')
    const listeners = new Set<(event: MediaQueryListEvent) => void>()
    let matches = false
    const query = {
      get matches() {
        return matches
      },
      addEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => {
        listeners.add(listener)
      },
      removeEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => {
        listeners.delete(listener)
      },
    } as unknown as MediaQueryList
    matchMedia.mockReturnValue(query)

    const wrapper = mountInput()
    try {
      const textarea = wrapper.get('textarea')
      expect(textarea.attributes('placeholder')).toBe('Message the agent...')

      matches = true
      for (const listener of listeners) listener({ matches } as MediaQueryListEvent)
      await nextTick()
      expect(textarea.attributes('placeholder')).toBe(
        'Message the agent...   Enter to send · Shift+Enter for a new line',
      )
    } finally {
      wrapper.unmount()
      matchMedia.mockRestore()
    }
  })

  it('always enables tools in the send payload without rendering an auto-tool toggle or chip', async () => {
    const wrapper = mountInput()
    expect(wrapper.find('[data-testid="automatic-tool-chip"]').exists()).toBe(false)
    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.find('[data-testid="automatic-tool-mode"]').exists()).toBe(false)

    await wrapper.get('textarea').setValue('hello agent')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual(['hello agent', { enableTools: true }])
    wrapper.unmount()
  })

  it('sends with tools enabled for a supported model without an auto-tool chip', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities: [
          capabilities[0],
          { ...capabilities[0], id: 'tavily_web_search', available: false, unavailable_reason: 'missing_credentials' },
        ],
        submissionError: null,
      },
    })
    expect(wrapper.find('[data-testid="automatic-tool-chip"]').exists()).toBe(false)
    await wrapper.get('textarea').setValue('nearest star system')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual(['nearest star system', { enableTools: true }])
    wrapper.unmount()
  })

  it('requires and submits an AWS connector choice when the project has multiple roles', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities: [{
          id: 'aws_read',
          version: '1.0.0',
          manifest_digest: 'e'.repeat(64),
          input_schema: {},
          output_schema: {},
          effect: 'read_only_external',
          permitted: true,
          required_connector_kinds: ['aws'],
          connector_readiness: { aws: 'ambiguous' },
        }],
        connectors: [
          { id: 'aws-one', kind: 'aws', visibility: 'project', name: 'Read role one', status: 'configured', revision: 1, is_default: false },
          { id: 'aws-two', kind: 'aws', visibility: 'project', name: 'Read role two', status: 'configured', revision: 1, is_default: false },
        ],
        submissionError: null,
      },
    })

    expect(wrapper.find('[data-testid="automatic-tool-chip"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="automatic-aws-connector-selection"]').exists()).toBe(true)
    await wrapper.get('textarea').setValue('List buckets I can read.')
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()

    await wrapper.get('[data-testid="automatic-aws-connector-selection"]').setValue('aws-two')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual([
      'List buckets I can read.',
      { enableTools: true, connectorSelections: { aws: 'aws-two' } },
    ])
    wrapper.unmount()
  })

  it('does not block sending when tools are restricted, fallbacks exist, or model lacks tool support', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: 'secondary-fixture',
        fallbackIds: ['primary-fixture'],
        catalogError: null,
        selectionDisabled: false,
        capabilities: [{
          ...capabilities[0],
          enabled: false,
          available: false,
          permitted: false,
          deployment_restricted: true,
          unavailable_reason: 'deployment_restricted',
        }],
        submissionError: null,
      },
    })

    expect(wrapper.find('span.text-destructive').exists()).toBe(false)
    await wrapper.get('textarea').setValue('hello even without tools')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('send')?.[0]).toEqual(['hello even without tools', { enableTools: true }])
    wrapper.unmount()
  })

  it('restores a draft when submission fails and never submits an IME confirmation', async () => {
    const wrapper = mountInput()
    await wrapper.get('textarea').setValue('keep this draft')
    await wrapper.get('textarea').trigger('keydown', { key: 'Enter', isComposing: true, keyCode: 229 })
    expect(wrapper.emitted('send')).toBeFalsy()

    await wrapper.get('form').trigger('submit')
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('')
    await wrapper.setProps({ submissionError: 'Failed to submit message. Please try again.' })
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('keep this draft')
    wrapper.unmount()
  })

  it('requires an explicit AWS connector when several roles are eligible', async () => {
    const secondAwsConnector = { ...awsConnector, id: 'aws-2', name: 'Audit role' }
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities: [{
          ...awsStorage,
          id: 'aws_read',
          connector_readiness: { aws: 'ambiguous' },
        }],
        connectors: [awsConnector, secondAwsConnector],
      },
    })

    expect(wrapper.find('[data-testid="automatic-tool-chip"]').exists()).toBe(false)
    await wrapper.get('[aria-label="AWS connector for automatic tools"]').setValue('aws-2')
    await wrapper.get('textarea').setValue('What is the storage usage?')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual([
      'What is the storage usage?',
      { enableTools: true, connectorSelections: { aws: 'aws-2' } },
    ])
    wrapper.unmount()
  })

  it('keeps direct AWS reads available without registered buckets', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities: [{
          ...awsMetadata,
          id: 'aws_read',
          required_connector_kinds: ['aws'],
          connector_readiness: { aws: 'ready' },
        }],
        connectors: [awsConnector],
      },
    })

    expect(wrapper.find('[data-testid="automatic-tool-chip"]').exists()).toBe(false)
    await wrapper.get('textarea').setValue('Check this bucket versioning configuration.')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual([
      'Check this bucket versioning configuration.',
      { enableTools: true },
    ])
    wrapper.unmount()
  })

  it('validates selected files and emits upload only for valid text or JSON files', async () => {
    const wrapper = mountInput()
    const input = wrapper.get('[data-testid="file-upload-input"]').element as HTMLInputElement

    const md = new File(['# hello'], 'notes.md', { type: 'text/markdown' })
    const png = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], 'img.png', { type: 'image/png' })
    const tooBig = new File(['x'], 'huge.txt', { type: 'text/plain' })
    Object.defineProperty(tooBig, 'size', { value: 8 * 1024 * 1024 + 1 })
    const badUtf8 = new File([new Uint8Array([0xff, 0xfe, 0x80])], 'bad.txt', { type: 'text/plain' })

    Object.defineProperty(input, 'files', {
      configurable: true,
      value: [md, png, tooBig, badUtf8],
    })
    await wrapper.get('[data-testid="file-upload-input"]').trigger('change')

    await vi.waitFor(() => expect(wrapper.emitted('upload')).toEqual([[[md]]]))
    const alerts = wrapper.get('[data-testid="upload-rejection-error"]').text()
    expect(alerts).toContain('img.png')
    expect(alerts).toContain('huge.txt')
    expect(alerts).toContain('bad.txt')
    wrapper.unmount()
  })

  it('rejects a 21st file when 20 attachments already exist', async () => {
    const twenty = Array.from({ length: 20 }, (_, i) => ({
      key: `k-${i}`,
      name: `f-${i}.txt`,
      size: 10,
      state: 'ready' as const,
      artifactId: `a-${i}`,
    }))
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities,
        attachments: twenty,
      },
    })
    const input = wrapper.get('[data-testid="file-upload-input"]').element as HTMLInputElement
    const extra = new File(['hi'], 'twentyone.txt', { type: 'text/plain' })
    Object.defineProperty(input, 'files', { configurable: true, value: [extra] })
    await wrapper.get('[data-testid="file-upload-input"]').trigger('change')

    expect(wrapper.emitted('upload')).toBeFalsy()
    expect(wrapper.get('[data-testid="upload-rejection-error"]').text()).toContain('at most 20 files')
    wrapper.unmount()
  })

  it('renders chip states, disables send while uploading, and sends ready artifactIds with tools enabled', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities,
        attachments: [
          { key: 'k1', name: 'one.md', size: 120, state: 'uploading' },
          { key: 'k2', name: 'two.json', size: 2048, state: 'failed', error: 'Upload failed' },
        ],
      },
    })

    const submit = wrapper.get('button[type="submit"]')
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)
    expect(submit.attributes('title')).toBe('Waiting for uploads')

    await wrapper.get('[data-testid="retry-attachment"]').trigger('click')
    expect(wrapper.emitted('retry-attachment')).toEqual([['k2']])

    await wrapper.findAll('[data-testid="remove-attachment"]')[1].trigger('click')
    expect(wrapper.emitted('remove-attachment')).toEqual([['k2']])

    await wrapper.setProps({
      attachments: [
        { key: 'k1', name: 'one.md', size: 120, state: 'ready', artifactId: 'art-1' },
        { key: 'k3', name: 'three.txt', size: 64, state: 'ready', artifactId: 'art-3' },
      ],
    })
    await wrapper.get('textarea[name="message"]').setValue('summarize these files')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]).toEqual([
      'summarize these files',
      { enableTools: true, artifactIds: ['art-1', 'art-3'] },
    ])
    wrapper.unmount()
  })

  it('hides Upload Files and omits artifactIds during clarification replies', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles: toolCapableProfiles,
        defaultProfileId: 'primary-fixture',
        selectedProfileId: null,
        fallbackIds: [],
        catalogError: null,
        selectionDisabled: false,
        capabilities,
        replyContext: true,
        attachments: [
          { key: 'k1', name: 'one.md', size: 120, state: 'ready', artifactId: 'art-1' },
        ],
      },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.find('[data-testid="upload-files-item"]').exists()).toBe(false)

    await wrapper.get('textarea').setValue('yes, proceed')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('send')?.[0]).toEqual(['yes, proceed'])
    wrapper.unmount()
  })
})
