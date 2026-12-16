import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useArtifactsStore } from '@/stores/artifacts'
import { artifactsApi } from '@/services/api'
import type { ArtifactSummary } from '@/types'

function makeArtifact(id: string, name: string): ArtifactSummary {
  return {
    id,
    sha256: 'a'.repeat(64),
    size_bytes: 12,
    media_type: 'text/plain',
    conversation_id: 'c1',
    project_id: 'p1',
    name,
    source: 'upload',
    status: 'ready',
    created_at: '2026-12-16T00:00:00Z',
    expires_at: null,
  }
}

describe('artifacts upload', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  it('sends raw bytes with Content-Type, Digest, Idempotency-Key, and X-Artifact-Name', async () => {
    const store = useArtifactsStore()
    const created = makeArtifact('a1', 'hello world.txt')
    const postSpy = vi.fn().mockResolvedValue({ data: created })
    vi.spyOn(artifactsApi, 'upload').mockImplementation(postSpy)

    const file = new File(['abc'], 'hello world.txt', { type: 'text/plain' })
    const result = await store.uploadFile('c1', file, 'key-1')

    expect(result).toEqual(created)
    expect(postSpy).toHaveBeenCalledTimes(1)
    const [convId, body, opts] = postSpy.mock.calls[0]
    expect(convId).toBe('c1')
    expect(body).toBeInstanceOf(ArrayBuffer)
    expect(opts).toEqual({
      mediaType: 'text/plain',
      digest: 'sha-256=ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=',
      idempotencyKey: 'key-1',
      name: 'hello world.txt',
    })
    expect(store.byConversation.get('c1')?.[0]?.id).toBe('a1')
  })

  it('caps concurrent uploads at 2 per conversation', async () => {
    const store = useArtifactsStore()
    let inFlight = 0
    let maxInFlight = 0
    const resolvers: Array<(v: { data: ArtifactSummary }) => void> = []

    vi.spyOn(artifactsApi, 'upload').mockImplementation(() => {
      inFlight += 1
      maxInFlight = Math.max(maxInFlight, inFlight)
      return new Promise((resolve) => {
        resolvers.push((value) => {
          inFlight -= 1
          resolve(value)
        })
      })
    })

    const p1 = store.uploadFile('c1', new File(['1'], 'one.txt'), 'k1')
    const p2 = store.uploadFile('c1', new File(['2'], 'two.txt'), 'k2')
    const p3 = store.uploadFile('c1', new File(['3'], 'three.txt'), 'k3')

    await vi.waitFor(() => expect(resolvers).toHaveLength(2))
    expect(maxInFlight).toBe(2)

    resolvers[0]({ data: makeArtifact('a1', 'one.txt') })
    await p1
    await vi.waitFor(() => expect(resolvers).toHaveLength(3))
    expect(maxInFlight).toBe(2)

    resolvers[1]({ data: makeArtifact('a2', 'two.txt') })
    resolvers[2]({ data: makeArtifact('a3', 'three.txt') })
    await Promise.all([p2, p3])
  })

  it('maps server error codes to user-facing messages', async () => {
    const store = useArtifactsStore()
    const file = new File(['abc'], 'notes.md')

    vi.spyOn(artifactsApi, 'upload').mockRejectedValueOnce({
      response: { status: 413, data: { detail: { error: { code: 'artifact_too_large', message: 'too big' } } } },
    })
    await expect(store.uploadFile('c1', file, 'k1')).rejects.toThrow('8 MiB')

    vi.spyOn(artifactsApi, 'upload').mockRejectedValueOnce({
      response: { status: 413, data: { detail: { error: { code: 'artifact_quota_exceeded', message: 'full' } } } },
    })
    await expect(store.uploadFile('c1', file, 'k2')).rejects.toThrow('quota')

    vi.spyOn(artifactsApi, 'upload').mockRejectedValueOnce({
      response: { status: 503, data: { detail: { error: { code: 'artifact_storage_unavailable', message: 'down' } } } },
    })
    await expect(store.uploadFile('c1', file, 'k3')).rejects.toThrow('unavailable')
  })

  it('builds the expected headers in artifactsApi.upload', async () => {
    const apiModule = await import('@/services/api')
    const postSpy = vi.spyOn(apiModule.default, 'post').mockResolvedValue({ data: makeArtifact('a1', 'a b.json') })

    await artifactsApi.upload('c/1', new ArrayBuffer(2), {
      mediaType: 'application/json',
      digest: 'sha-256=abc',
      idempotencyKey: 'idem-1',
      name: 'a b.json',
    })

    expect(postSpy).toHaveBeenCalledWith(
      '/conversations/c%2F1/artifacts',
      expect.any(ArrayBuffer),
      {
        headers: {
          'Content-Type': 'application/json',
          Digest: 'sha-256=abc',
          'Idempotency-Key': 'idem-1',
          'X-Artifact-Name': 'a%20b.json',
        },
      },
    )
  })
})
