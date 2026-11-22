<script setup lang="ts">
import { computed } from 'vue'
import type {
  TaskCardState,
  TaskPendingDecision,
  RecoveryAction,
  AllowanceLine,
  TaskCardStateV2,
  TaskSummaryV2,
  TaskDecisionResultV2,
} from '@/types'

interface Props {
  card?: TaskCardState | null
  readOnly?: boolean
  // The v6 card is the 17B2 fold's TaskCardStateV2; `lastResult` is the applied
  // TaskDecisionResultV2 — the ONLY place the continuation grant's grant_id is
  // ever NAMED (v6_contracts.py:TaskDecisionResultV2). Both are optional: the
  // legacy decision card stays byte-identical when neither is given.
  v6?: TaskCardStateV2 | null
  lastResult?: TaskDecisionResultV2 | null
}

const props = withDefaults(defineProps<Props>(), { card: null, readOnly: false, v6: null, lastResult: null })

const emit = defineEmits<{
  respond: [action: string, answer: string | null]
}>()

const RECOVERY_ORDER: RecoveryAction[] = ['abort', 'repeat_step', 'continue_next']
const RECOVERY_LABEL: Record<RecoveryAction, string> = {
  abort: 'Abort',
  repeat_step: 'Repeat the step',
  continue_next: 'Continue to the next step',
}
const KIND_LABEL = {
  plan_confirmation: 'Plan confirmation',
  clarification: 'A question to answer',
  configuration: 'A configuration to resume',
  recovery: 'A recovery choice',
}

// Why an unavailable option is unavailable, in the words a reader can act
// on. The backend's own blockers come first; the notes only apply when the
// records gave none.
const RECOVERY_NOTE: Record<RecoveryAction, string> = {
  abort: 'Aborting is always available',
  repeat_step: 'This step has reached its attempt limit',
  continue_next: 'A step that depends on this one cannot start yet',
}

const pending = computed<TaskPendingDecision | null>(() => props.card?.pendingDecision ?? null)
// A decision left over from a plan revision that is no longer under review
// stays visible, and nothing about it may be approved.
const stale = computed(() => pending.value !== null && props.card !== null &&
  pending.value!.plan_revision !== props.card!.currentRevision)
const eligible = computed(() => {
  const diagnosis = pending.value?.diagnosis
  return diagnosis?.eligible_actions ?? RECOVERY_ORDER
})

function blockedFor(action: string): boolean {
  if (!pending.value || props.readOnly || props.card?.submitting || stale.value) return true
  if (pending.value.kind === 'recovery') return !eligible.value.includes(action as RecoveryAction)
  return false
}

function reasonFor(action: RecoveryAction): string {
  const diagnosis = pending.value?.diagnosis
  if (!diagnosis) return ''
  if (eligible.value.includes(action)) return ''
  if (diagnosis.blockers?.length) return diagnosis.blockers.join(' ')
  return RECOVERY_NOTE[action]
}

// A suggestion is a label the reader may act on, never a preselected or
// auto-submitted choice.
const recommendedLabel = computed(() => {
  const action = pending.value?.diagnosis?.recommended_action
  return action ? `Suggested: ${RECOVERY_LABEL[action]}` : null
})

function choose(action: string, answer: string | null = null) {
  // The guard is the whole point: a control the records say is unavailable
  // cannot become a submission, and a superseded request never posts.
  if (blockedFor(action)) return
  emit('respond', action, answer)
}

// --- v6 decision surface (the 17B2 fold's TaskCardStateV2) -----------------

// The five v6 continuation actions, as labels a reader may act on — a label
// never preselects or auto-submits a choice.
const V6_ORDER = ['continue_execution', 'authorize_repair_cycle', 'continue_and_repair', 'provide_guidance', 'stop_task']
const V6_LABEL: Record<string, string> = {
  continue_execution: 'Continue execution',
  authorize_repair_cycle: 'Authorize repair cycle',
  continue_and_repair: 'Continue and repair',
  provide_guidance: 'Provide guidance',
  stop_task: 'Stop task',
}
const V6_CONTINUATION = ['continue_execution', 'authorize_repair_cycle', 'continue_and_repair']

// Display words over the disposition field — the WORD is read from the
// record, and an unknown word renders its raw value (vocabulary stays open).
const V6_DISPOSITION_WORD: Record<string, string> = {
  pending: 'Pending',
  verified: 'Verified',
  partial: 'Partial',
  blocked: 'Blocked',
  stopped: 'Stopped',
}

const v6Progress = computed<TaskSummaryV2 | null>(() => props.v6?.progress ?? null)
// P5: the DURABLE disposition word owns the heading. A successor run that
// delivered successfully never flips the task's recorded 'partial' into a
// verdict — the fold above keeps the word, and the card shows only it.
const v6DispositionWord = computed(() => {
  const word = v6Progress.value?.disposition ?? ''
  return V6_DISPOSITION_WORD[word] ?? word
})
const v6Heading = computed(() => {
  const summary = v6Progress.value
  if (!summary) return ''
  return `Task · ${v6DispositionWord.value} · plan revision ${summary.plan_revision}`
})
// P1 (19D, truthful): the attempt WORD is the summary's own attempt_count.
// No public per-attempt total exists — the six allowance dimensions (allowances.py:43)
// carry no "of M" denominator for attempts — so no denominator is invented and
// no limit is dressed up as one. The repair CYCLE count is its own record field
// and gets its own label, shown separately.
const v6AttemptLabel = computed(() => {
  const summary = v6Progress.value
  if (!summary) return ''
  return `attempt ${summary.attempt_count}`
})
const v6CycleLabel = computed(() => {
  const summary = v6Progress.value
  if (!summary) return ''
  return `cycle ${summary.cycle_count}`
})
const v6Waiting = computed(() => v6Progress.value?.pending_decision_id ?? null)
// P3 (19D, truthful): a grant is DATA the records carry, never client
// bookkeeping and never inference. The applied result's `grant_id` is the ONLY
// place a grant is ever NAMED (v6_contracts.py:TaskDecisionResultV2), so this
// label confirms exactly THAT applied result. Allowance headroom is not a grant:
// the old repair-grant inference from `repair_cycles` headroom is retired — the
// public six dimensions say nothing about a grant being authorized, and naming
// one from headroom would be a claim the records never made.
const continuationGrantLabel = computed(() => {
  if (!props.lastResult?.grant_id) return null
  return 'Continuation grant · confirmed by this result'
})
// P4: the durable door's hard cap. When ANY allowance line is spent-to-cap
// (consumed + reserved >= hard_cap), the three continuation actions lose
// their CLICK — never their visibility — and the reason quotes the records:
// the capped dimension, and spent of hard cap.
function v6CappedLine(): AllowanceLine | null {
  const lines = props.v6?.progress?.allowance_lines ?? []
  return lines.find((line) => line.consumed + line.reserved >= line.hard_cap) ?? null
}
const v6Capped = computed(() => v6CappedLine() !== null)
function v6Reason(action: string): string {
  if (!V6_CONTINUATION.includes(action)) return ''
  const line = v6CappedLine()
  if (!line) return ''
  return `${line.dimension} at hard cap · ${line.consumed + line.reserved} of ${line.hard_cap}`
}
function v6BlockedFor(action: string): boolean {
  if (!props.v6 || props.v6.readOnly || props.readOnly) return true
  return V6_CONTINUATION.includes(action) && v6Capped.value
}
function chooseV6(action: string, answer: string | null = null) {
  if (v6BlockedFor(action)) return
  emit('respond', action, answer)
}
</script>

<template>
  <section
    v-if="pending"
    data-testid="task-decision"
    :aria-label="KIND_LABEL[pending.kind]"
    aria-live="polite"
    class="gap-2 rounded-lg border border-border px-3 py-2"
  >
    <p data-testid="task-decision-heading" class="text-sm font-medium">
      {{ KIND_LABEL[pending.kind] }} · plan revision {{ pending.plan_revision }}
    </p>

    <p
      v-if="pending.prompt"
      data-testid="task-decision-prompt"
      class="text-sm text-muted-foreground"
    >
      {{ pending.prompt }}
    </p>

    <p
      v-if="stale"
      data-testid="task-decision-stale"
      aria-live="polite"
      class="text-xs text-muted-foreground"
    >
      This request belongs to a plan revision that was superseded; the card shows the current plan.
    </p>
    <p v-if="card?.submitting" role="status" class="text-xs text-muted-foreground">Sending choice…</p>
    <p v-if="card?.decisionError" data-testid="task-decision-error" role="alert" class="text-xs text-destructive">{{ card.decisionError }}</p>

    <!-- A recovery states what is known, what is not, and what could go
         wrong before any choice is offered. -->
    <div
      v-if="pending.diagnosis"
      data-testid="task-decision-diagnosis"
      class="flex gap-2 rounded-md bg-muted/30 px-2 py-1 text-xs"
    >
      <p data-testid="task-decision-explanation">
        {{ pending.diagnosis.explanation }} · attempt {{ pending.diagnosis.attempt }} of
        {{ pending.diagnosis.step_id }}
      </p>
      <ul v-if="pending.diagnosis.unknowns?.length" data-testid="task-decision-unknowns" class="m-0 p-0 list-none">
        <li v-for="unknown in pending.diagnosis.unknowns" :key="unknown">{{ unknown }}</li>
      </ul>
      <ul v-if="pending.diagnosis.risks?.length" data-testid="task-decision-risks" class="m-0 p-0 list-none">
        <li v-for="risk in pending.diagnosis.risks" :key="risk">{{ risk }}</li>
      </ul>
      <p
        v-if="recommendedLabel"
        data-testid="task-decision-recommended"
        class="text-xs text-muted-foreground"
      >
        {{ recommendedLabel }}
      </p>
    </div>

    <!-- Recovery offers all three choices every time; eligibility decides
         which one a click may send, and a suggestion is only a label. -->
    <div v-if="pending.kind === 'recovery'" data-testid="task-decision-choices" class="flex flex-wrap gap-2">
      <button
        v-for="action in RECOVERY_ORDER"
        :key="action"
        type="button"
        data-testid="task-decision-choice"
        :aria-label="RECOVERY_LABEL[action]"
        :aria-disabled="blockedFor(action) ? 'true' : undefined"
        :disabled="blockedFor(action)"
        @click="choose(action)"
        class="rounded-md px-2 py-1 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60"
      >
        <span :data-testid="`task-decision-choice-${action}`">{{ RECOVERY_LABEL[action] }}</span>
        <span
          v-if="reasonFor(action)"
          :data-testid="`task-decision-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >
          {{ reasonFor(action) }}
        </span>
      </button>
    </div>

    <div v-else-if="pending.kind === 'plan_confirmation'" data-testid="task-decision-confirm-actions" class="flex flex-wrap gap-2">
      <button
        type="button"
        data-testid="task-decision-confirm"
        aria-label="Approve this plan"
        :aria-disabled="blockedFor('confirm') ? 'true' : undefined"
        :disabled="blockedFor('confirm')"
        @click="choose('confirm')"
        class="rounded-md px-2 py-1 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60"
      >
        Approve plan
      </button>
      <button
        type="button"
        data-testid="task-decision-reject"
        aria-label="Reject this plan"
        :aria-disabled="blockedFor('reject') ? 'true' : undefined"
        :disabled="blockedFor('reject')"
        @click="choose('reject')"
        class="rounded-md px-2 py-1 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60"
      >
        Reject plan
      </button>
    </div>

    <div v-else-if="pending.kind === 'configuration'" data-testid="task-decision-configuration" class="flex flex-wrap gap-2">
      <button
        type="button"
        data-testid="task-decision-resume-configuration"
        aria-label="Resume with these settings"
        :aria-disabled="blockedFor('resume_configuration') ? 'true' : undefined"
        :disabled="blockedFor('resume_configuration')"
        @click="choose('resume_configuration')"
        class="rounded-md px-2 py-1 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60"
      >
        Resume with these settings
      </button>
    </div>

    <!-- One answer path: the composer. A typed reply is bound to this exact
         request, and it reaches the same decision endpoint the buttons do. -->
    <p
      v-else
      data-testid="task-decision-answer-in-composer"
      class="text-xs text-muted-foreground"
    >
      Answer in the composer below.
    </p>

    <!-- The recorded outcome stays after a request is settled: history is
         kept, never a second local task. -->
    <div
      v-if="card && card.resolvedDecisions.length"
      data-testid="task-decision-history"
      class="flex flex-wrap gap-2 text-xs text-muted-foreground"
    >
      <span v-for="entry in card.resolvedDecisions" :key="entry.request_id" data-testid="task-decision-resolved">
        {{ entry.kind ?? 'Decision' }} · {{ entry.state }}
      </span>
    </div>
  </section>

  <!-- The v6 card is a SIBLING surface: the legacy section above renders
       untouched when only `card` is given. Everything here reads the durable
       fold — disposition WORD, attempt data, allowance lines, the applied
       result — and every word is text interpolation, never markup. -->
  <section
    v-if="v6"
    data-testid="task-decision-v6"
    aria-label="Task decision"
    aria-live="polite"
    class="gap-2 rounded-lg border border-border px-3 py-2"
  >
    <p data-testid="task-decision-v6-heading" class="text-sm font-medium">{{ v6Heading }}</p>
    <p data-testid="task-decision-v6-attempt" class="text-xs text-muted-foreground">{{ v6AttemptLabel }}</p>
    <p data-testid="task-decision-v6-cycle" class="text-xs text-muted-foreground">{{ v6CycleLabel }}</p>
    <p v-if="v6Waiting" data-testid="task-decision-v6-waiting" class="text-xs text-muted-foreground">Waiting for you · open request {{ v6Waiting }}</p>

    <div v-if="continuationGrantLabel" data-testid="task-decision-v6-grants" class="flex flex-wrap gap-2 text-xs">
      <span v-if="continuationGrantLabel" data-testid="task-decision-grant-continuation">{{ continuationGrantLabel }}</span>
    </div>

    <!-- All five actions stay on the card; the hard cap removes only the
         CLICK of the three continuation choices, with the reason beside
         each so the reader knows why. -->
    <div data-testid="task-decision-v6-choices" class="flex flex-wrap gap-2">
      <button
        v-for="action in V6_ORDER"
        :key="action"
        type="button"
        :data-testid="`task-decision-v6-choice-${action}`"
        :aria-disabled="v6BlockedFor(action) ? 'true' : undefined"
        :disabled="v6BlockedFor(action)"
        @click="chooseV6(action)"
        class="rounded-md px-2 py-1 text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60"
      >
        <span :data-testid="`task-decision-v6-label-${action}`">{{ V6_LABEL[action] }}</span>
        <span
          v-if="v6Reason(action)"
          :data-testid="`task-decision-v6-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >{{ v6Reason(action) }}</span>
      </button>
    </div>
  </section>
</template>
