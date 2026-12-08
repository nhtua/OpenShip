import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import ToolAttachmentMenu from '@/components/chat/ToolAttachmentMenu.vue'
import type { CapabilitySummary } from '@/types'

const capabilities: CapabilitySummary[] = [
  {
    id: 'brave_web_search',
    version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    input_schema: {},
    output_schema: {},
    effect: 'read_only_external',
    enabled: true,
    available: true,
    unavailable_reason: null,
  },
  {
    id: 'tavily_web_search',
    version: '1.0.0',
    manifest_digest: 'b'.repeat(64),
    input_schema: {},
    output_schema: {},
    effect: 'read_only_external',
    enabled: true,
    available: false,
    unavailable_reason: 'missing_credentials',
  },
]

describe('ToolAttachmentMenu', () => {
  it('offers available tools, explains unavailable tools, and only attaches on selection', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { capabilities, selectedCapabilityId: null, disabled: false },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.text()).toContain('Brave Search')
    expect(wrapper.text()).toContain('Tavily Search')
    expect(wrapper.text()).toContain('Add a tool to this message')
    expect(wrapper.emitted('attach')).toBeFalsy()

    const tavily = wrapper.findAll('[data-testid="tool-choice"]').find((item) => item.text().includes('Tavily'))!
    expect(tavily.attributes('disabled')).toBeDefined()
    expect(tavily.text()).toContain('Add a search provider connection')

    await wrapper.findAll('[data-testid="tool-choice"]')[0].trigger('click')
    expect(wrapper.emitted('attach')?.[0]).toEqual([
      { id: 'brave_web_search', version: '1.0.0', manifest_digest: 'a'.repeat(64) },
    ])
  })

  it('closes with Escape and returns focus to the add button', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { capabilities, selectedCapabilityId: null, disabled: false },
      attachTo: document.body,
    })
    const trigger = wrapper.get('button[aria-label="Add tool"]')
    await trigger.trigger('click')
    await wrapper.get('[data-testid="tool-menu"]').trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('[data-testid="tool-menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('closes when the user clicks outside the tool menu', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { capabilities, selectedCapabilityId: null, disabled: false },
      attachTo: document.body,
    })
    const outside = document.createElement('button')
    document.body.append(outside)

    try {
      await wrapper.get('[aria-label="Add tool"]').trigger('click')
      expect(wrapper.find('[data-testid="tool-menu"]').exists()).toBe(true)

      outside.click()
      await nextTick()

      expect(wrapper.find('[data-testid="tool-menu"]').exists()).toBe(false)
    } finally {
      outside.remove()
      wrapper.unmount()
    }
  })

  it('moves between enabled tool choices with arrow keys', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      attachTo: document.body,
      props: {
        capabilities: capabilities.map((item) => ({
          ...item,
          available: true,
          unavailable_reason: null,
        })),
        selectedCapabilityId: null,
        disabled: false,
      },
    })
    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    const choices = wrapper.findAll('[data-testid="tool-choice"]')
    const automaticToggle = wrapper.get('[data-testid="automatic-tool-mode"]')
    expect(document.activeElement).toBe(automaticToggle.element)
    await automaticToggle.trigger('keydown', { key: 'ArrowDown' })
    expect(document.activeElement).toBe(choices[0].element)
    await choices[0].trigger('keydown', { key: 'ArrowUp' })
    expect(document.activeElement).toBe(automaticToggle.element)
    wrapper.unmount()
  })

  it('keeps local workspace tools automatic-only while leaving them available to chat', async () => {
    const workspaceRead: CapabilitySummary = {
      id: 'workspace_list_dir',
      version: '1.0.0',
      manifest_digest: 'c'.repeat(64),
      input_schema: {},
      output_schema: {},
      effect: 'read_only_local',
      enabled: true,
      available: true,
      unavailable_reason: null,
    }
    const workspaceWrite: CapabilitySummary = {
      id: 'workspace_write_file',
      version: '1.0.0',
      manifest_digest: 'd'.repeat(64),
      input_schema: {},
      output_schema: {},
      effect: 'mutating_local',
      enabled: true,
      available: true,
      unavailable_reason: null,
    }
    const wrapper = mount(ToolAttachmentMenu, {
      props: {
        capabilities: [...capabilities, workspaceRead, workspaceWrite],
        selectedCapabilityId: null,
        disabled: false,
      },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.findAll('[data-testid="tool-choice"]')).toHaveLength(2)
    expect(wrapper.get('[data-testid="automatic-tool-mode"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain('workspace_list_dir')
    expect(wrapper.text()).not.toContain('workspace_write_file')
    wrapper.unmount()
  })

  it('offers S3 storage as a direct maintained tool but keeps identity checks out of the model menu', async () => {
    const awsStorage: CapabilitySummary = {
      id: 'aws_s3_bucket_storage', version: '1.0.0', manifest_digest: 'd'.repeat(64),
      input_schema: {}, output_schema: {}, effect: 'read_only_external', enabled: true,
      available: true, unavailable_reason: null,
    }
    const identityCheck: CapabilitySummary = { ...awsStorage, id: 'aws_check_connection' }
    const wrapper = mount(ToolAttachmentMenu, {
      props: {
        capabilities: [...capabilities, awsStorage, identityCheck],
        selectedCapabilityId: null,
        disabled: false,
      },
    })

    await wrapper.get('[aria-label="Add tool"]').trigger('click')
    expect(wrapper.text()).toContain('S3 bucket storage')
    expect(wrapper.text()).not.toContain('aws_check_connection')
    const storage = wrapper.findAll('[data-testid="tool-choice"]').find((item) => item.text().includes('S3'))!
    await storage.trigger('click')
    expect(wrapper.emitted('attach')?.[0]).toEqual([{
      id: 'aws_s3_bucket_storage', version: '1.0.0', manifest_digest: 'd'.repeat(64),
    }])
    wrapper.unmount()
  })

  it('shows disabled and deployment-restricted tools with a useful reason', async () => {
    const restricted = {
      ...capabilities[0],
      id: 'tavily_web_search',
      enabled: false,
      available: false,
      permitted: false,
      deployment_restricted: true,
      unavailable_reason: 'deployment_restricted' as const,
      policy_enabled: true,
      required_connector_kinds: ['tavily'] as const,
      connector_readiness: { tavily: 'ready' as const },
    }
    const wrapper = mount(ToolAttachmentMenu, {
      props: { capabilities: [restricted], selectedCapabilityId: null, disabled: false },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')

    const choice = wrapper.get('[data-testid="tool-choice"]')
    expect((choice.element as HTMLButtonElement).disabled).toBe(true)
    expect(choice.text()).toContain('Restricted by TOOL_ENABLED_IDS')
    expect(wrapper.emitted('attach')).toBeFalsy()
    wrapper.unmount()
  })

  it('offers direct AWS read helpers without requiring a saved bucket binding', async () => {
    const metadata: CapabilitySummary = {
      id: 'aws_s3_bucket_metadata',
      version: '1.0.0',
      manifest_digest: 'd'.repeat(64),
      input_schema: {},
      output_schema: {},
      effect: 'read_only_external',
      enabled: true,
      available: true,
      unavailable_reason: null,
      required_connector_kinds: ['aws'],
      connector_readiness: { aws: 'ready' },
    }
    const wrapper = mount(ToolAttachmentMenu, {
      props: {
        capabilities: [...capabilities, metadata],
        selectedCapabilityId: null,
        disabled: false,
      },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    const choice = wrapper.findAll('[data-testid="tool-choice"]')
      .find((item) => item.text().includes('S3 bucket metadata'))!
    expect(choice.attributes('disabled')).toBeUndefined()
    await choice.trigger('click')
    expect(wrapper.emitted('attach')?.[0]).toEqual([{
      id: 'aws_s3_bucket_metadata', version: '1.0.0', manifest_digest: 'd'.repeat(64),
    }])

    wrapper.unmount()
  })
})
