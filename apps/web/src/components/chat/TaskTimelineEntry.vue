<script setup lang="ts">
import { computed } from 'vue'
import type { TaskCardState, TaskCardStateV2 } from '@/types'
import TaskDecision from './TaskDecision.vue'

const props = defineProps<{
  card?: TaskCardState | null
  planRevision?: number | null
  readOnly?: boolean
  v6?: TaskCardStateV2 | null
}>()
const emit = defineEmits<{
  respond: [action: string, answer: string | null]
  // 19D: the v6 lane's own respond, naming the TASK (the view routes it to
  // the maintained task-scoped door, POST /tasks/{task_id}/decisions).
  'respond-v6': [action: string, answer: string | null]
}>()
const targetRevision = computed(() => props.planRevision ?? props.card?.currentRevision ?? null)
const plan = computed(() => {
  const card = props.card
  if (!card || targetRevision.value === null) return null
  return card.planRevisions.find((item) => item.revision === targetRevision.value) ?? null
})
const pendingForRevision = computed(() => {
  const card = props.card
  const pending = card?.pendingDecision
  if (!card || !pending) return null
  if (targetRevision.value === null) return pending
  if (pending.plan_revision === targetRevision.value) return pending
  // If a pending decision names a revision that has no dedicated plan card
  // (e.g. revision 0 clarification/recovery), keep it on the latest card.
  const hasDedicatedCard = card.planRevisions.some((item) => item.revision === pending.plan_revision)
  return !hasDedicatedCard && targetRevision.value === card.currentRevision ? pending : null
})
const outcome = computed(() => {
  const resolved = props.card?.resolvedDecisions ?? []
  if (targetRevision.value === null) return resolved.at(-1)
  return [...resolved].reverse().find((entry) => entry.plan_revision === targetRevision.value)
})
const outcomeLabel = computed(() => outcome.value?.state === 'confirmed' ? 'Confirmed' : outcome.value?.state)
// What the run was pinned to. A Copilot plan is gated by a decision request;
// an Auto plan is not, so a plan with nothing under review says so rather than
// leaving a reader looking for a choice that the records never opened.
const modeWord = computed(() => {
  const mode = props.card?.progress.mode
  return mode === 'auto' ? 'Auto' : mode === 'copilot' ? 'Copilot' : null
})
const heading = computed(() => ['Task', modeWord.value, plan.value ? `Plan revision ${plan.value.revision}` : 'Decision']
  .filter(Boolean)
  .join(' · '))
const confirmationNote = computed(() => {
  const card = props.card
  if (!card) return null
  return card.progress.mode === 'auto' && !pendingForRevision.value && !outcome.value
    ? 'No confirmation was asked'
    : null
})

// 19D: does this entry carry a legacy pending decision at all? (The card is
// optional now: a v6-only entry has none.)
const legacyPending = computed(() => Boolean(pendingForRevision.value))
// And does the durable v6 read name an OPEN request? That alone decides whether
// the v6 decision surface mounts — a pending id in an event never hydrates a
// binding, and the choice only becomes a command once the card carries one
// (taskProgress.v6CommandFor refuses a missing or stale binding).
const v6OpenDecision = computed(() => Boolean(props.v6?.progress?.pending_decision_id) && !legacyPending.value)
// 19D fix 1 (finding 6b): the RESULT-bearing surface must stay mounted once the
// submission resolves — the mount condition is pending decision OR resolved
// result present, so the applied result never disappears right after a
// successful submit. The interactive controls inside stay honest: TaskDecision
// disables every choice when no request is open (its binding is stale by
// definition), showing the applied result instead.
const v6LaneMounted = computed(() => v6OpenDecision.value || Boolean(props.v6?.lastResult))

// The v6 lane word — from the DURABLE fields alone, no status invented from
// run state: an open request waits; the disposition WORD the records hold
// wins when it is terminal; a live lane says repairing once its cycle count
// is non-zero and running while it does not.
const v6LaneWord = computed(() => {
  const summary = props.v6?.progress
  if (!summary) return null
  if (summary.pending_decision_id) return 'waiting'
  if (summary.disposition !== 'pending') return summary.disposition
  return summary.cycle_count > 0 ? 'repairing' : 'running'
})
</script>

<template>
  <div class="message flex min-w-0 items-start gap-4" data-testid="task-timeline-entry">
    <div class="flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary text-xs font-bold text-primary-foreground" aria-hidden="true">OS</div>
    <section class="min-w-0 max-w-full flex-1 rounded-lg border border-border bg-card px-4 py-3 md:max-w-2xl" aria-label="Task interaction">
      <p class="text-xs font-semibold text-muted-foreground">{{ heading }}</p>
      <p v-if="confirmationNote" data-testid="task-confirmation-note" class="mt-1 text-xs text-muted-foreground">{{ confirmationNote }}</p>
      <p v-if="v6" data-testid="task-lane-v6" class="mt-1 text-xs text-muted-foreground">Task {{ v6.progress.task_id }} · {{ v6LaneWord }}</p>
      <ol v-if="plan && (!outcomeLabel || legacyPending)" class="mt-2 list-decimal space-y-1 pl-5 text-sm">
        <li v-for="step in plan.steps" :key="step.id">{{ step.intent }}</li>
      </ol>
      <TaskDecision
        v-if="legacyPending"
        class="mt-3"
        :card="card"
        :read-only="readOnly"
        @respond="(action, answer) => emit('respond', action, answer)"
      />
      <p v-else-if="outcomeLabel" class="mt-2 text-xs text-muted-foreground">{{ outcomeLabel }}</p>
      <!-- 19D: the v6 lane's decision mount, reached when the DURABLE read
           names an open request. The choice emits `respond-v6`, which the
           stream forwards and the view submits through the maintained task-
           scoped door — the same single door, never a second one. -->
      <!-- 19D fix 1 (finding 6b): mounted when the lane is PENDING or a
           resolved RESULT is present — history stays visible, never a
           second local task. -->
      <TaskDecision
        v-else-if="v6LaneMounted"
        class="mt-3"
        :v6="v6"
        :last-result="v6?.lastResult"
        :read-only="readOnly"
        @respond="(action, answer) => emit('respond-v6', action, answer)"
      />
    </section>
  </div>
</template>
