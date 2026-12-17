import { nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { describe, test, expect, beforeEach, vi } from 'vitest'
import LoginView from '@/views/LoginView.vue'
import RegisterView from '@/views/RegisterView.vue'
import ChatView from '@/views/ChatView.vue'
import ProfileView from '@/views/ProfileView.vue'
import { useAuthStore } from '@/stores/auth'
import api from '@/services/api'
import { mountWithRouter } from './helpers/mountWithRouter'
import { healthyChatApiGet } from './helpers/chatFixtures'

vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
}))

const mockApi = vi.mocked(api)

// Minimal router for testing
function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', name: 'login', component: { template: '<div>Login</div>' } },
      { path: '/register', name: 'register', component: { template: '<div>Register</div>' } },
      { path: '/', name: 'chat', component: { template: '<div>Chat</div>' } },
    ],
  })
}

const createLoginWrapper = () => {
  setActivePinia(createPinia())
  return mount(LoginView, { global: { plugins: [createTestRouter()] } })
}

describe('LoginView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  test('renders form', () => {
    const wrapper = createLoginWrapper()
    expect(wrapper.find('form').exists()).toBe(true)
    expect(wrapper.find('input[name="username"]').exists()).toBe(true)
    expect(wrapper.find('input[name="password"]').exists()).toBe(true)
  })

  test('displays sign in heading', () => {
    const wrapper = createLoginWrapper()
    expect(wrapper.find('h2').text()).toBe('Sign In')
  })

  test('has register link', () => {
    const wrapper = createLoginWrapper()
    expect(wrapper.find('a[href="/register"]').exists()).toBe(true)
  })

  test('submit button is disabled while loading', async () => {
    const wrapper = createLoginWrapper()
    const auth = useAuthStore()
    auth.isLoading = true
    await nextTick()
    const btn = wrapper.find('button[type="submit"]')
    expect(btn.element.disabled).toBe(true)
  })

  test('shows error message on login failure', async () => {
    const wrapper = createLoginWrapper()
    const auth = useAuthStore()
    auth.error = 'Invalid credentials'
    await nextTick()
    const alert = wrapper.find('[class*="text-destructive"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('Invalid credentials')
  })

  test.each([
    ['/conversation/c2?view=files#latest', '/conversation/c2?view=files#latest'],
    ['https://example.test/', '/'],
    ['//example.test/', '/'],
    ['/unrecognized-page', '/'],
    ['/login', '/'],
  ])('handles the sign-in return URL %s safely', async (redirect, expectedPath) => {
    const { wrapper, router } = await mountWithRouter(LoginView, `/login?redirect=${encodeURIComponent(redirect)}`)
    vi.spyOn(useAuthStore(), 'login').mockResolvedValue({ success: true })
    await wrapper.get('input[name="username"]').setValue('testuser')
    await wrapper.get('input[name="password"]').setValue('password123')
    await wrapper.get('form').trigger('submit')

    await vi.waitFor(() => expect(router.currentRoute.value.fullPath).toBe(expectedPath))
    wrapper.unmount()
  })

  test('preserves the bookmarked conversation when moving to registration', async () => {
    const { wrapper, router } = await mountWithRouter(LoginView, '/login?redirect=/conversation/c2')
    await wrapper.get('a[href^="/register"]').trigger('click')

    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/register')
      expect(router.currentRoute.value.query.redirect).toBe('/conversation/c2')
    })
    wrapper.unmount()
  })
})

describe('RegisterView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  test('renders form', () => {
    const wrapper = mount(RegisterView, {
      global: { plugins: [createTestRouter()] },
    })
    expect(wrapper.find('form').exists()).toBe(true)
    expect(wrapper.find('input[name="username"]').exists()).toBe(true)
    expect(wrapper.find('input[name="email"]').exists()).toBe(true)
    expect(wrapper.find('input[name="password"]').exists()).toBe(true)
    expect(wrapper.find('input[name="confirmPassword"]').exists()).toBe(true)
  })

  test('displays create account heading', () => {
    const wrapper = mount(RegisterView, {
      global: { plugins: [createTestRouter()] },
    })
    expect(wrapper.find('h2').text()).toBe('Create Account')
  })

  test('has sign in link', () => {
    const wrapper = mount(RegisterView, {
      global: { plugins: [createTestRouter()] },
    })
    expect(wrapper.find('a[href="/login"]').exists()).toBe(true)
  })

  test('opens the bookmarked conversation after successful registration', async () => {
    const { wrapper, router } = await mountWithRouter(RegisterView, '/register?redirect=/conversation/c2')
    vi.spyOn(useAuthStore(), 'register').mockResolvedValue({ success: true })
    await wrapper.get('input[name="username"]').setValue('testuser')
    await wrapper.get('input[name="email"]').setValue('test@example.com')
    await wrapper.get('input[name="password"]').setValue('password123')
    await wrapper.get('input[name="confirmPassword"]').setValue('password123')
    await wrapper.get('form').trigger('submit')

    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/conversation/c2'))
    wrapper.unmount()
  })

  test('validation rejects short password', async () => {
    const wrapper = mount(RegisterView, {
      global: { plugins: [createTestRouter()] },
    })
    await wrapper.find('input[name="username"]').setValue('testuser')
    await wrapper.find('input[name="email"]').setValue('test@example.com')
    await wrapper.find('input[name="password"]').setValue('short')
    await wrapper.find('input[name="confirmPassword"]').setValue('short')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    const alert = wrapper.find('[class*="text-destructive"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('at least 8 characters')
  })

  test('validation rejects mismatched passwords', async () => {
    const wrapper = mount(RegisterView, {
      global: { plugins: [createTestRouter()] },
    })
    await wrapper.find('input[name="username"]').setValue('testuser')
    await wrapper.find('input[name="email"]').setValue('test@example.com')
    await wrapper.find('input[name="password"]').setValue('password123')
    await wrapper.find('input[name="confirmPassword"]').setValue('different1')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    const alert = wrapper.find('[class*="text-destructive"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('do not match')
  })
})

describe('ChatView', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    localStorage.clear()
    vi.clearAllMocks()
    mockApi.get.mockImplementation(
      (async (url: string) => healthyChatApiGet(url)) as never,
    )
    mockApi.post.mockResolvedValue({ data: null })
  })

  test('renders new conversation button', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    expect(wrapper.text()).toContain('New Conversation')
  })

  test('shows Profile in the expanded feature menu and Sign Out inside ProfileView', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const auth = useAuthStore()
    auth.user = { id: '1', username: 'testuser', email: 'test@example.com' }
    auth.token = 'test-token'
    await nextTick()

    expect(wrapper.text()).not.toContain('Sign Out')
    await wrapper.get('[data-testid="feature-menu-toggle"]').trigger('click')
    expect(wrapper.get('a[aria-label="Profile"]').attributes('href')).toBe('/profile')
    expect(wrapper.text()).not.toContain('Sign Out')

    const { wrapper: profileWrapper } = await mountWithRouter(ProfileView, '/profile')
    const profileAuth = useAuthStore()
    profileAuth.user = { id: '1', username: 'testuser', email: 'test@example.com' }
    profileAuth.token = 'test-token'
    await nextTick()

    expect(profileWrapper.text()).toContain('testuser')
    expect(profileWrapper.text()).toContain('test@example.com')
    expect(profileWrapper.text()).toContain('Sign Out')
  })

  test('renders homepage empty hero in chat stream area without composer', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await nextTick()
    expect(wrapper.find('[data-testid="home-ship-art"]').exists()).toBe(true)
    expect(wrapper.find('input[placeholder="What are you doing today?"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="composer"]').exists()).toBe(false)
  })
})

describe('Auth Store', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  test('initial state has no user', () => {
    const auth = useAuthStore()
    expect(auth.user).toBeNull()
    expect(auth.token).toBeNull()
  })

  test('logout clears state and localStorage', () => {
    const auth = useAuthStore()
    auth.token = 'some-token'
    auth.user = { id: '1', username: 'testuser', email: 'test@example.com' }
    auth.logout()
    expect(auth.token).toBeNull()
    expect(auth.user).toBeNull()
    expect(localStorage.getItem('access_token')).toBeNull()
  })
})
