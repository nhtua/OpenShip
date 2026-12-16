<script setup lang="ts">
import { computed, ref } from 'vue'
import { useChatStore } from '@/stores/chat'
import { useTaskProgressStore } from '@/stores/taskProgress'
import { decisionButtonClass } from '@/lib/decisionStyles'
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
// 19D fix 4 (Important 3): the bounded authenticated refresh could not cover
// the requested moment — an EXPLICIT retryable state, so the reader never
// faces a silently stuck card. Display of card state only; no authority.
const v6RefreshPending = computed(() => props.v6?.decisionPendingRefresh === true)
// 19H fix 2 (R2): DISPLAY-ONLY view of retained outcome-lane settling debt
// for this card's conversation (a copy of the store accessor — never an
// authority the fold consults; the retry control below already re-arms it).
const v6LaneDebt = computed(() => {
  try {
    return useChatStore().laneDebtForTask(props.v6?.task_id ?? '')
  } catch {
    // Mounted outside an active pinia (a bare component mount, no app): the
    // card has no lane state to show — display-only, never a crash.
    return 0
  }
})
// 19D fix 5 (Important 4): the bounded retry CONTROL exists ONLY while the
// card itself carries the pending-refresh state — the door the card's own
// task names, no second authority and no new payload field; one
// authenticated re-fetch burst per click (the card flips once covered).
const v6Retryable = computed(() =>
  props.v6?.decisionPendingRefresh === true &&
  useTaskProgressStore().v6RetryRequestedFor(props.v6?.task_id ?? ''),
)
// 19H fix 4 (F1): the no-door copy states RETENTION and where the debt would be
// covered — it may NEVER promise that a future burst WILL run (nothing in the
// store schedules one: re-arming needs the door-gated click below, or another
// qualifying read/event, and 19D fix 5 recorded that debt can stay unresolved
// indefinitely). The door-present copy stays TRUE ("the retry below re-arms it"
// — that click routes through the maintained retryLaneRefresh door). Door
// UNCHANGED: 19D fix 5's card-state gate only, no second door, no new payload
// field, no new authority, no consent semantics.
const v6DebtSettlingCopy = computed(
  () => v6Retryable.value
    ? 'the retry below re-arms it at the server'
    : 'retained until an authenticated settling read covers it',
)
// P3 (19D fix 1, ruling 6a — neutral): a result's `grant_id` confirms ONLY
// that THIS applied result carried a grant. The public result field does not
// distinguish a continuation grant from a repair-cycle grant (the backend mints
// grants for both, v6_decisions.py:266-275 and :852), so the wording never says
// "continuation" or "repair" — no kind is claimed from an ID alone. Allowance
// headroom is still not a grant: nothing renders when the result names none.
const grantLabel = computed(() => {
  if (!props.lastResult?.grant_id) return null
  return 'Grant confirmed by this result'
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
// 19D fix 1 (finding 4): is the card's hydrated binding USABLE for a command?
// Exactly what `taskProgress.v6CommandFor` accepts — no binding, a binding whose
// request is not the one the durable read says is open, or a submission already
// in flight. Mirroring the door here is not a second authority: it only makes
// the refusal VISIBLE, so a reader never sees an enabled control that silently
// does nothing. The door stays the sole authority for what it accepts.
const v6BindingUsable = computed(() => {
  const card = props.v6
  if (!card || card.submitting) return false
  const binding = card.decisionBinding
  if (!binding) return false
  return card.progress.pending_decision_id === binding.request.request_id
})
function v6UnusableReason(): string {
  if (props.v6?.submitting) return 'this choice is already being sent'
  const card = props.v6
  if (!card) return ''
  // 19D fix 4 (Important 3): the retryable state owns its own wording — the
  // card says the authenticated refresh is pending, not "no binding" silence.
  if (card.decisionPendingRefresh) return 'authenticated refresh pending · the next event retries it'
  // A settled card has NOTHING to answer: the applied result stays shown
  // (19D fix 1, finding 6b keeps the result surface mounted), and the
  // controls say why nothing can be sent.
  if (!card.progress.pending_decision_id) return 'no open request on this card · the recorded state stays shown'
  const binding = card.decisionBinding
  if (!binding) return 'no hydrated binding for this request · the card shows the recorded state'
  return 'open request differs from this binding · the card shows the recorded state'
}
function v6Reason(action: string): string {
  if (!V6_CONTINUATION.includes(action)) return ''
  const line = v6CappedLine()
  if (line) return `${line.dimension} at hard cap · ${line.consumed + line.reserved} of ${line.hard_cap}`
  return ''
}
// The cap reason explains only the three continuation controls; a missing or
// stale binding explains every control, since none of them can be sent.
function v6ReasonFor(action: string): string {
  const cap = v6Reason(action)
  if (cap) return cap
  return v6BindingUsable.value ? '' : v6UnusableReason()
}
function v6BlockedFor(action: string): boolean {
  if (!props.v6 || props.v6.readOnly || props.readOnly) return true
  if (!v6BindingUsable.value) return true
  return V6_CONTINUATION.includes(action) && v6Capped.value
}
function chooseV6(action: string, answer: string | null = null) {
  if (v6BlockedFor(action)) return
  if (action === 'provide_guidance' && answer === null) {
    v6GuidanceOpen.value = !v6GuidanceOpen.value
    return
  }
  emit('respond', action, answer)
}
const V6_PLAN_ACTIONS = ['confirm', 'reject']
const V6_PLAN_LABEL: Record<string, string> = {
  confirm: 'Approve plan',
  reject: 'Reject plan',
}
const V6_CONFIG_ACTIONS = ['resume_configuration', 'stop_task']
const V6_CONFIG_LABEL: Record<string, string> = {
  resume_configuration: 'Resume with these settings',
  stop_task: 'Stop task',
}
const V6_RECOVERY_ACTIONS = ['repeat_step', 'continue_next', 'stop_task']
const V6_RECOVERY_LABEL: Record<string, string> = {
  repeat_step: 'Repeat step',
  continue_next: 'Continue to the next step',
  stop_task: 'Stop task',
}
const v6GuidanceOpen = ref(false)
const v6GuidanceText = ref('')
function submitV6Guidance() {
  const trimmed = v6GuidanceText.value.trim()
  if (!trimmed || v6BlockedFor('provide_guidance')) return
  emit('respond', 'provide_guidance', trimmed)
  v6GuidanceText.value = ''
  v6GuidanceOpen.value = false
}
const V6_KIND_LABEL: Record<string, string> = {
  plan_confirmation: 'Approve plan',
  clarification: 'Clarification needed',
  configuration: 'Configuration needed',
  recovery: 'Step recovery',
  execution_continuation: 'Continue execution',
  repair_cycle: 'Repair cycle',
  combined_continuation: 'Continue and repair',
}
const V6_FALLBACK_PROMPT: Record<string, string> = {
  plan_confirmation: 'Review this plan revision and approve or reject it before execution continues.',
  clarification: 'The agent needs additional details from you before it can continue.',
  configuration: 'Connector configuration is required before continuing.',
  recovery: 'The current step paused for recovery. Choose how you would like to proceed.',
  execution_continuation: 'This task reached an execution checkpoint. Choose whether to continue or stop.',
  repair_cycle: 'This step needs another repair cycle to proceed. Choose how to continue.',
  combined_continuation: 'Choose whether to continue execution and authorize another repair cycle.',
}
const v6RequestKind = computed(() => props.v6?.decisionBinding?.request?.kind ?? '')
const v6KindLabel = computed(() => V6_KIND_LABEL[v6RequestKind.value] ?? null)
const v6Diagnosis = computed(
  () => props.v6?.decisionBinding?.request?.diagnosis?.trim() || null,
)
const v6Prompt = computed(() => {
  const pending = props.v6?.pendingDecision
  const legacyPrompt = pending && 'prompt' in pending ? pending.prompt?.trim() : ''
  const prompt =
    props.v6?.decisionBinding?.request?.prompt?.trim() ||
    legacyPrompt ||
    ''
  if (prompt) return prompt
  if (v6Waiting.value && !v6Diagnosis.value && v6RequestKind.value) {
    return V6_FALLBACK_PROMPT[v6RequestKind.value] ?? null
  }
  return null
})
const v6PlanControls = computed(() => v6RequestKind.value === 'plan_confirmation')
const v6ComposerAnswer = computed(() => v6RequestKind.value === 'clarification')
const v6ConfigControls = computed(() => v6RequestKind.value === 'configuration')
const v6RecoveryControls = computed(() => v6RequestKind.value === 'recovery')
const v6ContinuationControls = computed(
  () =>
    !v6PlanControls.value &&
    !v6ComposerAnswer.value &&
    !v6ConfigControls.value &&
    !v6RecoveryControls.value,
)
// 19D fix 5 (Important 4): the retry control reaches the MAINTAINED
// authenticated door via the chat store — BOUNDED: enabled only while the
// card itself says pending-refresh (checked again at the door: the card's
// CURRENT state, not the mounted snapshot), one burst per click.
function retryV6Refresh(): void {
  const card = props.v6
  if (!card || card.decisionPendingRefresh !== true) return
  useChatStore().retryV6Refresh(card.task_id)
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
        :class="decisionButtonClass(action)"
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
        :class="decisionButtonClass('confirm')"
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
        :class="decisionButtonClass('reject')"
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
        :class="decisionButtonClass('resume_configuration')"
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
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <p data-testid="task-decision-v6-heading" class="text-sm font-medium">
        <span v-if="v6KindLabel && v6Waiting">{{ v6KindLabel }} · </span>{{ v6Heading }}
      </p>
      <div class="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
        <span data-testid="task-decision-v6-attempt">{{ v6AttemptLabel }}</span>
        <span aria-hidden="true">·</span>
        <span data-testid="task-decision-v6-cycle">{{ v6CycleLabel }}</span>
        <template v-if="v6Waiting">
          <span aria-hidden="true">·</span>
          <span data-testid="task-decision-v6-waiting">Waiting for your response</span>
        </template>
      </div>
    </div>
    <p
      v-if="v6Prompt"
      data-testid="task-decision-v6-prompt"
      class="mt-1.5 whitespace-pre-wrap text-sm text-foreground"
    >{{ v6Prompt }}</p>
    <p
      v-if="v6Diagnosis"
      data-testid="task-decision-v6-diagnosis"
      class="mt-1.5 rounded-md bg-muted/30 px-2.5 py-1.5 whitespace-pre-wrap text-xs text-muted-foreground"
    >{{ v6Diagnosis }}</p>
    <p v-if="v6RefreshPending" data-testid="task-decision-v6-refresh" role="status" class="text-xs text-muted-foreground">Refresh pending · retry below · the next durable event retries the authenticated read</p>
    <p v-if="v6LaneDebt > 0" data-testid="task-decision-lane-debt" role="status" class="text-xs text-muted-foreground">lane settling debt {{ v6LaneDebt }} · {{ v6DebtSettlingCopy }}</p>
    <p v-if="v6.submitting" data-testid="task-decision-v6-submitting" role="status" class="text-xs text-muted-foreground">Sending choice…</p>
    <p v-if="v6.decisionError" data-testid="task-decision-v6-error" role="alert" class="text-xs text-destructive">{{ v6.decisionError }}</p>
    <button
      v-if="v6Retryable"
      type="button"
      data-testid="task-decision-v6-retry"
      aria-label="Retry the authenticated refresh now"
      @click="retryV6Refresh()"
      :class="decisionButtonClass('retry')"
    >Retry refresh</button>

    <!-- 19D fix 1 (6a): the grant claim is the applied result's own — the
         wording names NO kind, because the public result field does not
         distinguish a continuation grant from a repair-cycle grant. -->
    <div v-if="grantLabel" data-testid="task-decision-v6-grants" class="flex flex-wrap gap-2 text-xs">
      <span v-if="grantLabel" data-testid="task-decision-grant">{{ grantLabel }}</span>
    </div>

    <!-- The OPEN request's own kind answers it: each wait renders only the
         choices valid for its kind, while all choices still reach the same
         maintained task-scoped decision endpoint. -->
    <p v-if="v6ComposerAnswer" data-testid="task-decision-v6-answer-in-composer" class="text-xs text-muted-foreground">Answer in the composer below.</p>
    <div v-else-if="v6PlanControls" data-testid="task-decision-v6-plan-actions" class="flex flex-wrap gap-2">
      <button
        v-for="action in V6_PLAN_ACTIONS"
        :key="action"
        type="button"
        :data-testid="`task-decision-v6-choice-${action}`"
        :aria-disabled="v6BlockedFor(action) ? 'true' : undefined"
        :disabled="v6BlockedFor(action)"
        @click="chooseV6(action)"
        :class="decisionButtonClass(action)"
      >
        <span :data-testid="`task-decision-v6-label-${action}`">{{ V6_PLAN_LABEL[action] }}</span>
        <span
          v-if="v6ReasonFor(action)"
          :data-testid="`task-decision-v6-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >{{ v6ReasonFor(action) }}</span>
      </button>
    </div>

    <div v-else-if="v6ConfigControls" data-testid="task-decision-v6-config-actions" class="flex flex-wrap gap-2">
      <button
        v-for="action in V6_CONFIG_ACTIONS"
        :key="action"
        type="button"
        :data-testid="`task-decision-v6-choice-${action}`"
        :aria-disabled="v6BlockedFor(action) ? 'true' : undefined"
        :disabled="v6BlockedFor(action)"
        @click="chooseV6(action)"
        :class="decisionButtonClass(action)"
      >
        <span :data-testid="`task-decision-v6-label-${action}`">{{ V6_CONFIG_LABEL[action] }}</span>
        <span
          v-if="v6ReasonFor(action)"
          :data-testid="`task-decision-v6-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >{{ v6ReasonFor(action) }}</span>
      </button>
    </div>

    <div v-else-if="v6RecoveryControls" data-testid="task-decision-v6-recovery-actions" class="flex flex-wrap gap-2">
      <button
        v-for="action in V6_RECOVERY_ACTIONS"
        :key="action"
        type="button"
        :data-testid="`task-decision-v6-choice-${action}`"
        :aria-disabled="v6BlockedFor(action) ? 'true' : undefined"
        :disabled="v6BlockedFor(action)"
        @click="chooseV6(action)"
        :class="decisionButtonClass(action)"
      >
        <span :data-testid="`task-decision-v6-label-${action}`">{{ V6_RECOVERY_LABEL[action] }}</span>
        <span
          v-if="v6ReasonFor(action)"
          :data-testid="`task-decision-v6-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >{{ v6ReasonFor(action) }}</span>
      </button>
    </div>

    <!-- Continuation waits keep all five choices; the hard cap removes only
         the CLICK of the three continuation choices, with the reason beside
         each so the reader knows why. -->
    <div v-else-if="v6ContinuationControls" data-testid="task-decision-v6-choices" class="flex flex-wrap gap-2">
      <button
        v-for="action in V6_ORDER"
        :key="action"
        type="button"
        :data-testid="`task-decision-v6-choice-${action}`"
        :aria-disabled="v6BlockedFor(action) ? 'true' : undefined"
        :disabled="v6BlockedFor(action)"
        @click="chooseV6(action)"
        :class="decisionButtonClass(action)"
      >
        <span :data-testid="`task-decision-v6-label-${action}`">{{ V6_LABEL[action] }}</span>
        <span
          v-if="v6ReasonFor(action)"
          :data-testid="`task-decision-v6-reason-${action}`"
          aria-live="polite"
          class="text-xs text-muted-foreground"
        >{{ v6ReasonFor(action) }}</span>
      </button>
    </div>

    <form
      v-if="v6GuidanceOpen && v6ContinuationControls && v6BindingUsable"
      data-testid="task-decision-v6-guidance-form"
      class="mt-2 flex flex-wrap items-center gap-2"
      @submit.prevent="submitV6Guidance"
    >
      <input
        v-model="v6GuidanceText"
        type="text"
        data-testid="task-decision-v6-guidance-input"
        placeholder="Enter guidance for this task…"
        aria-label="Guidance for this task"
        class="min-w-0 flex-1 rounded-md border border-input bg-background px-2.5 py-1 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <button
        type="submit"
        data-testid="task-decision-v6-guidance-submit"
        :disabled="!v6GuidanceText.trim()"
        :class="decisionButtonClass('submit_guidance')"
      >
        Send guidance
      </button>
    </form>
  </section>
</template>
