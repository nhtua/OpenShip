export const MAX_UPLOAD_BYTES = 8 * 1024 * 1024
export const MAX_ATTACHMENTS = 20

const TEXT_EXTENSIONS = [
  '.txt',
  '.md',
  '.csv',
  '.tsv',
  '.log',
  '.yaml',
  '.yml',
  '.toml',
  '.ini',
  '.cfg',
  '.conf',
  '.env.example',
  '.xml',
  '.html',
  '.sql',
  '.sh',
  '.py',
  '.js',
  '.ts',
  '.tf',
  '.hcl',
  '.go',
  '.rs',
  '.java',
  '.rb',
  '.dockerfile',
] as const

const TEXT_FILENAMES = new Set(['dockerfile', 'makefile'])

export const UPLOAD_ACCEPT = ['.json', ...TEXT_EXTENSIONS].join(',')

export type UploadMediaType = 'text/plain' | 'application/json'

export function classifyUpload(file: Pick<File, 'name'>): UploadMediaType | null {
  const lower = file.name.trim().toLowerCase()
  if (!lower) return null
  if (lower.endsWith('.json')) return 'application/json'
  if (TEXT_FILENAMES.has(lower)) return 'text/plain'
  if (TEXT_EXTENSIONS.some((ext) => lower.endsWith(ext))) return 'text/plain'
  return null
}

export async function isUtf8Prefix(file: Blob): Promise<boolean> {
  const slice = file.slice(0, 8192)
  const bytes = new Uint8Array(await slice.arrayBuffer())
  try {
    new TextDecoder('utf-8', { fatal: true }).decode(bytes, { stream: file.size > 8192 })
    return true
  } catch {
    return false
  }
}

export async function sha256Digest(bytes: ArrayBuffer): Promise<string> {
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))
  let binary = ''
  for (const byte of hash) binary += String.fromCharCode(byte)
  return `sha-256=${btoa(binary)}`
}

export function isValidArtifactName(name: string): boolean {
  if (!name || name === '.' || name === '..') return false
  if (name.includes('/') || name.includes('\\')) return false
  for (let i = 0; i < name.length; i += 1) {
    const code = name.charCodeAt(i)
    if (code < 32 || code === 127) return false
  }
  return new TextEncoder().encode(name).length <= 255
}

export function encodeArtifactName(name: string): string {
  return encodeURIComponent(name)
}

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  const units = ['KB', 'MB', 'GB']
  let amount = bytes / 1024
  let index = 0
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024
    index += 1
  }
  return `${Number(amount.toFixed(1))} ${units[index]}`
}
