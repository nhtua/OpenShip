import { describe, it, expect, beforeEach } from 'vitest'
import { mountWithRouter } from './helpers/mountWithRouter'
import AppLayout from '@/layouts/AppLayout.vue'
import type { Conversation } from '@/types'

const conversations: Conversation[] = [
  {
    id: 'c1',
    title: 'Deploy pipeline',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  },
  {
    id: 'c2',
    title: 'Scale up web',
    created_at: '2026-01-02T00:00:00Z',
    updated_at: '2026-01-02T00:00:00Z',
  },
]

describe('AppLayout', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    localStorage.clear()
    document.cookie = 'sidebar_state=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/'
  })

  it('renders named navigation, header, and main landmarks', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/')
    expect(wrapper.find('nav').exists()).toBe(true)
    expect(wrapper.find('header').exists()).toBe(true)
    expect(wrapper.find('main').exists()).toBe(true)
  })

  it('marks exactly one route as the active page', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/')
    expect(wrapper.findAll('[aria-current="page"]').length).toBe(1)
  })

  it('forwards archived conversation recovery from the history menu', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', { conversations: [] })
    document.body.appendChild(wrapper.element)
    await wrapper.get('button[aria-label="Conversation history actions"]').trigger('click')
    await wrapper.vm.$nextTick()
    const archivedItem = document.body.querySelector('[role="menuitem"]')
    expect(archivedItem?.textContent).toContain('Archived conversations')
    archivedItem?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('showArchivedConversations')).toEqual([[]])
  })

  it('opens a project dropdown with the current workspace selected', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [{ id: 'project-1', name: 'Personal Workspace' }],
      currentProjectId: 'project-1',
    })
    const trigger = wrapper.get('[data-testid="project-selector-trigger"]')

    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(trigger.classes()).toContain('gap-2')
    await trigger.trigger('click')

    expect(trigger.attributes('aria-expanded')).toBe('true')
    const menu = wrapper.get('[data-testid="project-selector-menu"]')
    expect(menu.text()).toContain('Personal Workspace')
    expect(menu.find('[aria-checked="true"]').text()).toContain('Personal Workspace')
  })

  it('emits an owned project selection from the project menu', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [
        { id: 'project-1', name: 'Production' },
        { id: 'project-2', name: 'Sandbox' },
      ],
      currentProjectId: 'project-1',
    })
    await wrapper.get('[data-testid="project-selector-trigger"]').trigger('click')
    await wrapper.findAll('[role="menuitemradio"]')[1].trigger('click')

    expect(wrapper.emitted('selectProject')).toEqual([['project-2']])
  })

  it('offers project creation and emits the trimmed name', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [{ id: 'project-1', name: 'Production' }],
      currentProjectId: 'project-1',
    })
    await wrapper.get('[data-testid="project-selector-trigger"]').trigger('click')
    await wrapper.get('[data-testid="create-project-trigger"]').trigger('click')
    await wrapper.get('input[aria-label="New project name"]').setValue('  Sandbox  ')
    await wrapper.get('button[aria-label="Create project"]').trigger('click')

    expect(wrapper.emitted('createProject')).toEqual([['Sandbox']])
  })

  it('keeps the project creation form open after selecting Create project', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [{ id: 'project-1', name: 'Production' }],
      currentProjectId: 'project-1',
    })
    await wrapper.get('[data-testid="project-selector-trigger"]').trigger('click')
    await wrapper.get('[data-testid="create-project-trigger"]').trigger('click')

    expect(wrapper.get('[role="dialog"][aria-label="Create project"]').exists()).toBe(true)
    expect(wrapper.get('input[aria-label="New project name"]').exists()).toBe(true)
  })

  it('collapses the feature menu by default and expands to show Profile and Settings without Sign Out', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [{ id: 'project-1', name: 'Production' }],
      currentProjectId: 'project-1',
      username: 'testuser',
    })

    expect(wrapper.text()).not.toContain('Agent Workspace')
    expect(wrapper.get('a[aria-label="OpenShip"]').attributes('href')).toBe('/')

    const toggle = wrapper.get('[data-testid="feature-menu-toggle"]')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(toggle.find('i.pi-cog').exists()).toBe(true)
    expect(toggle.find('i.pi-chevron-up').exists()).toBe(true)
    expect(toggle.text()).toContain('Setting')
    expect(wrapper.find('#sidebar-feature-menu').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Workflows')
    expect(wrapper.text()).not.toContain('Profile')
    expect(wrapper.text()).not.toContain('Sign Out')

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(toggle.find('i.pi-cog').exists()).toBe(true)
    expect(toggle.find('i.pi-chevron-down').exists()).toBe(true)
    expect(toggle.text()).toContain('Setting')
    const featureMenu = wrapper.get('#sidebar-feature-menu')
    expect(featureMenu.text()).toContain('Workflows')
    expect(featureMenu.text()).toContain('Connectors')
    expect(featureMenu.text()).toContain('Settings')
    expect(featureMenu.text()).toContain('Profile')
    expect(featureMenu.get('a[aria-label="Project Settings"]').attributes('href'))
      .toBe('/projects/project-1/settings')
    expect(featureMenu.get('a[aria-label="Profile"]').attributes('href'))
      .toBe('/profile')
    expect(wrapper.text()).not.toContain('Sign Out')

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('#sidebar-feature-menu').exists()).toBe(false)
  })

  it('persists feature menu expansion across remounts and renders all conversations without truncation', async () => {
    const manyConversations: Conversation[] = Array.from({ length: 12 }, (_, idx) => ({
      id: `conv-${idx + 1}`,
      title: `Conversation ${idx + 1}`,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    }))

    const firstMount = await mountWithRouter(AppLayout, '/', {
      conversations: manyConversations,
    })
    expect(firstMount.wrapper.text()).not.toContain('Show')
    for (const conv of manyConversations) {
      expect(firstMount.wrapper.text()).toContain(conv.title)
    }

    await firstMount.wrapper.get('[data-testid="feature-menu-toggle"]').trigger('click')
    expect(localStorage.getItem('openship-feature-menu-open')).toBe('true')
    firstMount.wrapper.unmount()

    const secondMount = await mountWithRouter(AppLayout, '/', {
      conversations: manyConversations,
    })
    expect(secondMount.wrapper.get('[data-testid="feature-menu-toggle"]').attributes('aria-expanded')).toBe('true')
    expect(secondMount.wrapper.find('#sidebar-feature-menu').exists()).toBe(true)

    await secondMount.wrapper.get('[data-testid="feature-menu-toggle"]').trigger('click')
    expect(localStorage.getItem('openship-feature-menu-open')).toBe('false')
    secondMount.wrapper.unmount()

    const thirdMount = await mountWithRouter(AppLayout, '/', {
      conversations: manyConversations,
    })
    expect(thirdMount.wrapper.get('[data-testid="feature-menu-toggle"]').attributes('aria-expanded')).toBe('false')
    expect(thirdMount.wrapper.find('#sidebar-feature-menu').exists()).toBe(false)
  })

  it('closes the project dropdown on outside click and Escape', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      projects: [{ id: 'project-1', name: 'Personal Workspace' }],
      currentProjectId: 'project-1',
    })
    const trigger = wrapper.get('[data-testid="project-selector-trigger"]')

    await trigger.trigger('click')
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(trigger.attributes('aria-expanded')).toBe('false')

    await trigger.trigger('click')
    await wrapper.get('[data-testid="project-selector-menu"] [role="menuitemradio"]')
      .trigger('keydown', { key: 'Escape' })
    expect(trigger.attributes('aria-expanded')).toBe('false')
  })

  it('uses compact conversation labels and clearly highlights the selected conversation', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      conversations,
      currentConversationId: 'c2',
    })
    const activeRow = wrapper
      .findAll('[data-slot="sidebar-menu-button"]')
      .find((row) => row.text().includes('Scale up web'))
    const inactiveRow = wrapper
      .findAll('[data-slot="sidebar-menu-button"]')
      .find((row) => row.text().includes('Deploy pipeline'))

    expect(activeRow?.attributes('data-active')).toBe('true')
    expect(activeRow?.classes()).toContain('text-[13px]')
    expect(activeRow?.get('[data-testid="conversation-title"]').classes()).toContain('text-primary')
    expect(activeRow?.get('[data-testid="conversation-title"]').classes()).toContain('font-semibold')
    expect(inactiveRow?.classes()).toContain('text-[13px]')
    expect(inactiveRow?.get('[data-testid="conversation-title"]').classes()).not.toContain('text-primary')
  })

  it('emits createConversation immediately on button click', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/')
    const newButton = wrapper
      .findAll('button')
      .find((b) => b.text().includes('New Conversation'))
    expect(newButton, 'New Conversation button').toBeTruthy()
    await newButton!.trigger('click')
    expect(wrapper.emitted('createConversation')).toEqual([['New Conversation']])
  })

  it('emits selectConversation when a conversation row is clicked', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      conversations,
      currentConversationId: 'c2',
    })
    const row = wrapper
      .findAll('button')
      .find((b) => b.text().includes('Deploy pipeline'))
    expect(row, 'conversation row').toBeTruthy()
    await row!.trigger('click')
    expect(wrapper.emitted('selectConversation')).toEqual([['c1']])
  })

  it('shows the empty state when there are no conversations', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/')
    expect(wrapper.text()).toContain('No conversations yet')
  })

  it('shows a compact conversation-files control in the top navigation', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      conversations,
      currentConversationId: 'c1',
      showConversationFiles: true,
      conversationFilesOpen: false,
      conversationFileCount: 3,
    })

    const trigger = wrapper.get('[data-testid="conversation-files-trigger"]')
    expect(trigger.attributes('aria-label')).toContain('Open conversation files')
    expect(trigger.text()).toContain('3')
    await trigger.trigger('click')
    expect(wrapper.emitted('toggleConversationFiles')).toHaveLength(1)
  })

  it('has no fake workspace/session text or enabled no-op controls', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      conversations,
      currentConversationId: 'c1',
    })
    const text = wrapper.text()
    for (const forbidden of [
      'web-platform',
      'Session #',
      'Provision & Build',
      'staging-env',
      'prod-infra',
      'Export',
      'Stop',
    ]) {
      expect(text, `forbidden text "${forbidden}"`).not.toContain(forbidden)
    }
  })

  it('disables conversation mutations while busy', async () => {
    const { wrapper } = await mountWithRouter(AppLayout, '/', {
      conversations,
      currentConversationId: 'c1',
      busy: true,
    })
    const newButton = wrapper
      .findAll('button')
      .find((b) => b.text().includes('New Conversation'))
    expect(newButton!.element).toBeInstanceOf(HTMLButtonElement)
    expect((newButton!.element as HTMLButtonElement).disabled).toBe(true)

    const row = wrapper
      .findAll('button')
      .find((b) => b.text().includes('Deploy pipeline'))
    expect((row!.element as HTMLButtonElement).disabled).toBe(true)
  })
})
