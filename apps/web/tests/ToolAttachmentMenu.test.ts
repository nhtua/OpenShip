import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import ToolAttachmentMenu from '@/components/chat/ToolAttachmentMenu.vue'

describe('ToolAttachmentMenu', () => {
  it('shows Upload Files, Skills, and GitHub Repo without automatic-tool toggle', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { disabled: false },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.text()).toContain('Add to this message')
    expect(wrapper.text()).not.toContain('Let the model use tools automatically')
    expect(wrapper.find('[data-testid="automatic-tool-mode"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Attach one tool to run it directly')
    expect(wrapper.text()).not.toContain('Brave Search')
    expect(wrapper.findAll('[data-testid="tool-choice"]')).toHaveLength(0)

    const items = wrapper.findAll('[role="menuitem"]')
    expect(items).toHaveLength(3)

    const upload = wrapper.get('[data-testid="upload-files-item"]')
    expect(upload.text()).toContain('Upload Files')
    expect(upload.find('i.pi-cloud-upload').exists()).toBe(true)
    expect(upload.attributes('disabled')).toBeUndefined()

    const skills = wrapper.get('[data-testid="skills-item"]')
    expect(skills.text()).toContain('Skills')
    expect(skills.text()).toContain('Coming soon')
    expect(skills.find('i.pi-book').exists()).toBe(true)
    expect(skills.attributes('disabled')).toBeDefined()

    const github = wrapper.get('[data-testid="github-repo-item"]')
    expect(github.text()).toContain('GitHub Repo')
    expect(github.text()).toContain('Coming soon')
    expect(github.find('i.pi-github').exists()).toBe(true)
    expect(github.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('emits upload-files and closes the menu when Upload Files is clicked', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { disabled: false },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    await wrapper.get('[data-testid="upload-files-item"]').trigger('click')

    expect(wrapper.emitted('upload-files')).toHaveLength(1)
    expect(wrapper.find('[data-testid="tool-menu"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hides Upload Files when hideUpload is true', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { disabled: false, hideUpload: true },
    })

    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    expect(wrapper.find('[data-testid="upload-files-item"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="skills-item"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="github-repo-item"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('closes with Escape and returns focus to the add button', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { disabled: false },
      attachTo: document.body,
    })
    const trigger = wrapper.get('button[aria-label="Add tool"]')
    await trigger.trigger('click')
    await wrapper.get('[data-testid="tool-menu"]').trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('[data-testid="tool-menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('closes when the user clicks outside the menu', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      props: { disabled: false },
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

  it('focuses Upload Files when opened and keeps arrow navigation on enabled items', async () => {
    const wrapper = mount(ToolAttachmentMenu, {
      attachTo: document.body,
      props: { disabled: false },
    })
    await wrapper.get('button[aria-label="Add tool"]').trigger('click')
    const uploadItem = wrapper.get('[data-testid="upload-files-item"]')
    expect(document.activeElement).toBe(uploadItem.element)

    await uploadItem.trigger('keydown', { key: 'ArrowDown' })
    expect(document.activeElement).toBe(uploadItem.element)

    await uploadItem.trigger('keydown', { key: 'ArrowUp' })
    expect(document.activeElement).toBe(uploadItem.element)
    wrapper.unmount()
  })
})
