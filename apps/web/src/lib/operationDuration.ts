import { computed, onBeforeUnmount, onMounted, ref, watch, type ComputedRef } from 'vue'
import type { ToolOperationSummary } from '@/types'

const ACTIVE_STATUSES = new Set(['admitted', 'dispatching', 'running'])
const SETTLED_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted'])

/** Format an elapsed millisecond duration concisely for tool card headers. */
export function formatOperationDuration(milliseconds: number): string {
  if (milliseconds < 60_000) return `${(milliseconds / 1000).toFixed(1)}s`
  const seconds = Math.floor(milliseconds / 1000)
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const remainder = seconds % 60
  if (hours) return `${hours}h ${minutes}m`
  return `${minutes}m ${remainder}s`
}

/** Track live-updating or settled duration for a tool operation card. */
export function useOperationDuration(
  getOperation: () => ToolOperationSummary,
): { durationText: ComputedRef<string | null> } {
  const now = ref(Date.now())
  let durationTimer: number | null = null

  const isActive = computed(() => ACTIVE_STATUSES.has(getOperation().status))
  const isSettled = computed(() => SETTLED_STATUSES.has(getOperation().status))

  const durationText = computed(() => {
    const operation = getOperation()
    const startIso = operation.attempts?.[0]?.dispatch_started_at ?? operation.created_at
    if (!startIso) return null
    const started = Date.parse(startIso)
    const endIso = operation.finished_at ?? (isSettled.value ? operation.updated_at : null)
    const finished = endIso ? Date.parse(endIso) : (isActive.value ? now.value : Number.NaN)
    if (!Number.isFinite(started) || !Number.isFinite(finished) || finished < started) return null
    return formatOperationDuration(finished - started)
  })

  function syncTimer(): void {
    if (isActive.value && durationTimer === null) {
      now.value = Date.now()
      durationTimer = window.setInterval(() => {
        now.value = Date.now()
      }, 1000)
    } else if (!isActive.value && durationTimer !== null) {
      window.clearInterval(durationTimer)
      durationTimer = null
    }
  }

  watch(() => getOperation().status, syncTimer)
  onMounted(syncTimer)
  onBeforeUnmount(() => {
    if (durationTimer !== null) {
      window.clearInterval(durationTimer)
      durationTimer = null
    }
  })

  return { durationText }
}
