import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ChatInput from '@/components/chat/ChatInput.vue'
import { modelProfileCatalog } from './helpers/chatFixtures'
import type { CapabilitySummary, ConnectorUsage, ModelProfileItem } from '@/types'

const profiles: ModelProfileItem[] = modelProfileCatalog.profiles.map((profile) => ({
  ...profile,
  capabilities: { ...profile.capabilities, tool_calls: profile.profile_id === 'primary-fixture' },
}))

const capability: CapabilitySummary = {
  id: 'aws_read', version: '1.0.0', manifest_digest: 'a'.repeat(64),
  input_schema: {}, output_schema: {}, effect: 'read_only_external', enabled: true,
  available: true, unavailable_reason: null, permitted: true,
  required_connector_kinds: ['aws'], connector_readiness: { aws: 'ambiguous' },
}

const connectors: ConnectorUsage[] = [
  { id: 'global-aws', kind: 'aws', visibility: 'global', name: 'Shared AWS', status: 'configured', revision: 2, is_default: true },
  { id: 'project-aws', kind: 'aws', visibility: 'project', name: 'Project AWS', status: 'configured', revision: 1, is_default: false },
]

describe('connector selection', () => {
  it('submits the explicitly selected AWS connector identity', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles,
        defaultProfileId: 'primary-fixture', selectedProfileId: null, fallbackIds: [],
        catalogError: null, selectionDisabled: false, capabilities: [capability],
        connectors, defaultConnectorIds: { aws: 'global-aws' },
      },
    })

    const selector = wrapper.get('[data-testid="automatic-aws-connector-selection"]')
    expect(selector.text()).toContain('Shared AWS')
    expect(selector.text()).toContain('Project AWS')
    await selector.setValue('project-aws')
    await wrapper.get('textarea').setValue('list S3 buckets')
    await wrapper.get('form').trigger('submit')

    expect(wrapper.emitted('send')?.[0]?.[1]).toMatchObject({
      enableTools: true,
      connectorSelections: { aws: 'project-aws' },
    })
    wrapper.unmount()
  })

  it('keeps submit disabled when AWS choices are ambiguous and no default is selected', async () => {
    const wrapper = mount(ChatInput, {
      props: {
        profiles,
        defaultProfileId: 'primary-fixture', selectedProfileId: null, fallbackIds: [],
        catalogError: null, selectionDisabled: false, capabilities: [capability], connectors,
        defaultConnectorIds: {},
      },
    })
    await wrapper.get('textarea').setValue('list S3 buckets')

    expect((wrapper.get('button[type="submit"]').element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('Choose an AWS Connector')
    wrapper.unmount()
  })
})
