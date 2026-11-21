import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import SessionStatus from '@/components/chat/SessionStatus.vue'
import type { SessionBlockerSummary, SessionSummaryV1 } from '@/types'

// The session card reads the durable status WORD from the folded record — an
// `idle` session is NOT a completed conversation (17B-D4/P8), waiting shows
// the blocker in already-public words, an unknown word fails closed, and a
// hostile durable literal renders as inert text (P6). Nothing is inferred and
// no raw string ever becomes markup.

const HOSTILE = '<img onerror=alert(1) on src=x>'

function session(fields: Record<string, unknown>): SessionSummaryV1 {
  // The wire record mirrored field-for-field in @/types; tests seed the
  // exact payload shapes the folded store carries.
  return fields as unknown as SessionSummaryV1
}

function baseSession(overrides: Record<string, unknown> = {}): SessionSummaryV1 {
  return session({
    schema_version: 1,
    session_id: 'session-1',
    epoch: 3,
    status: 'idle',
    run_id: null,
    task_id: null,
    blocker: null,
    ...overrides,
  })
}

describe('SessionStatus', () => {
  it('renders idle as idle with no completion affordance', () => {
    const wrapper = mount(SessionStatus, { props: { session: baseSession() } })
    expect(wrapper.get('[data-testid="session-status-word"]').text()).toBe('Idle')
    // An idle session never claims the conversation finished: no affordance,
    // no completion copy.
    expect(wrapper.findAll('button')).toHaveLength(0)
    expect(wrapper.find('[data-testid="session-completion"]').exists()).toBe(false)
    const rendered = wrapper.text().toLowerCase()
    expect(rendered.includes('completed')).toBe(false)
    expect(rendered.includes('finished')).toBe(false)
    expect(rendered.includes('conversation ended')).toBe(false)
    wrapper.unmount()
  })

  it('renders exactly one distinct word per durable status word', () => {
    const words: Record<string, string> = {
      idle: 'Idle',
      executing: 'Executing',
      waiting: 'Waiting',
      blocked: 'Blocked',
      archived: 'Archived',
    }
    const rendered = new Set<string>()
    for (const [status, word] of Object.entries(words)) {
      const wrapper = mount(SessionStatus, { props: { session: baseSession({ status }) } })
      expect(wrapper.get('[data-testid="session-status-word"]').text()).toBe(word)
      rendered.add(wrapper.get('[data-testid="session-status-word"]').text())
      wrapper.unmount()
    }
    expect(rendered.size).toBe(Object.entries(words).length)
    // A null session — a legacy conversation with no v6 row — claims nothing.
    const empty = mount(SessionStatus, { props: { session: null } })
    expect(empty.find('[data-testid="session-status"]').exists()).toBe(false)
    expect(empty.text().trim()).toBe('')
    empty.unmount()
  })

  it('waiting shows the blocker summary in already-public words', () => {
    const blocker: SessionBlockerSummary = {
      id: 'blocker-1',
      request_id: 'request-1',
      reason: 'An AWS connector must be configured before this session can continue.',
      configuration_digest: 'c'.repeat(64),
      expires_at: '2026-11-13T10:00:00Z',
      connector_kind: 'aws',
      connector_visibility: 'global',
      connector_revision: 4,
      connector_id: 'connector-1',
    }
    const wrapper = mount(SessionStatus, { props: { session: baseSession({ status: 'waiting', blocker }) } })
    expect(wrapper.get('[data-testid="session-status-word"]').text()).toBe('Waiting')
    expect(wrapper.find('[data-testid="session-blocker"]').exists()).toBe(true)
    const blockerWords = wrapper.get('[data-testid="session-blocker"]').text()
    expect(blockerWords).toContain(blocker.reason)
    expect(blockerWords).toContain('aws')
    expect(blockerWords).toContain(blocker.configuration_digest)
    expect(blockerWords).toContain('2026-11-13T10:00:00Z')
    // The already-public words only — no ledger internals render beside them.
    expect(wrapper.text().includes('checkpoint')).toBe(false)
    expect(wrapper.text().includes('fence')).toBe(false)
    wrapper.unmount()
  })

  it('renders a hostile blocker reason as literal hostile <img onerror=...> text with no generated element', () => {
    const wrapper = mount(SessionStatus, {
      props: {
        session: baseSession({
          status: 'waiting',
          blocker: {
            id: 'blocker-1',
            request_id: 'request-1',
            reason: HOSTILE,
            configuration_digest: 'c'.repeat(64),
            expires_at: '2026-11-13T10:00:00Z',
            connector_kind: 'brave',
            connector_visibility: 'global',
            connector_revision: 1,
            connector_id: 'connector-1',
          },
        }),
      },
    })
    // The literal survives as TEXT, byte-for-byte — display, not markup.
    expect(wrapper.get('[data-testid="session-blocker"]').text()).toContain(HOSTILE)
    // Inertness: zero generated elements, zero handlers, no HTML parsing.
    expect(wrapper.html().includes('<img')).toBe(false)
    expect(wrapper.findAll('img')).toHaveLength(0)
    expect(wrapper.element.querySelectorAll('[onerror]').length).toBe(0)
    wrapper.unmount()
  })

  it('fails closed on an unknown status word without a guessed mapping', () => {
    const wrapper = mount(SessionStatus, { props: { session: baseSession({ status: 'paused' }) } })
    // Vocabulary fields stay strings: the raw word renders NEUTRALLY.
    expect(wrapper.get('[data-testid="session-status-word"]').text()).toBe('paused')
    // The card never guesses a known word for an unknown one.
    const rendered = wrapper.get('[data-testid="session-status-word"]').text()
    for (const known of ['Idle', 'Executing', 'Waiting', 'Blocked', 'Archived']) {
      expect(rendered).not.toBe(known)
    }
    wrapper.unmount()
  })
})
