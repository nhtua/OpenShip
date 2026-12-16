import { describe, expect, it } from 'vitest'
import {
  classifyUpload,
  encodeArtifactName,
  isUtf8Prefix,
  isValidArtifactName,
  sha256Digest,
} from '@/lib/uploadFiles'

describe('uploadFiles', () => {
  it('classifies JSON, text extensions, Dockerfile, Makefile, and rejects unsupported files', () => {
    expect(classifyUpload({ name: 'config.json' })).toBe('application/json')
    expect(classifyUpload({ name: 'CONFIG.JSON' })).toBe('application/json')
    expect(classifyUpload({ name: 'notes.md' })).toBe('text/plain')
    expect(classifyUpload({ name: 'main.tf' })).toBe('text/plain')
    expect(classifyUpload({ name: '.env.example' })).toBe('text/plain')
    expect(classifyUpload({ name: 'Dockerfile' })).toBe('text/plain')
    expect(classifyUpload({ name: 'Makefile' })).toBe('text/plain')
    expect(classifyUpload({ name: 'photo.png' })).toBeNull()
    expect(classifyUpload({ name: 'archive.zip' })).toBeNull()
    expect(classifyUpload({ name: 'noextension' })).toBeNull()
  })

  it('computes RFC SHA-256 Digest header for known test vector', async () => {
    const bytes = new TextEncoder().encode('abc').buffer
    await expect(sha256Digest(bytes)).resolves.toBe(
      'sha-256=ungWv48Bz+pBQUDeXa4iI7ADYaOWF3qctBD/YfIAFa0=',
    )
  })

  it('validates UTF-8 prefix and rejects binary bytes', async () => {
    const valid = new Blob(['hello — world\n'], { type: 'text/plain' })
    await expect(isUtf8Prefix(valid)).resolves.toBe(true)

    const invalid = new Blob([new Uint8Array([0xff, 0xfe, 0x00, 0x80])])
    await expect(isUtf8Prefix(invalid)).resolves.toBe(false)
  })

  it('handles multi-byte UTF-8 character split across the 8 KiB prefix boundary', async () => {
    const prefix = new Uint8Array(8193)
    prefix.fill(0x61, 0, 8191)
    // 4-byte emoji U+1F600 (F0 9F 98 80) starting at byte 8191 (split at 8192)
    prefix.set([0xf0, 0x9f, 0x98, 0x80].slice(0, 2), 8191)
    const split = new Blob([prefix, new Uint8Array([0x98, 0x80])])
    await expect(isUtf8Prefix(split)).resolves.toBe(true)
  })

  it('validates and percent-encodes artifact names', () => {
    expect(encodeArtifactName('my notes (1).md')).toBe('my%20notes%20(1).md')
    expect(isValidArtifactName('notes.md')).toBe(true)
    expect(isValidArtifactName('..')).toBe(false)
    expect(isValidArtifactName('dir/file.txt')).toBe(false)
    expect(isValidArtifactName('a'.repeat(256))).toBe(false)
  })
})
