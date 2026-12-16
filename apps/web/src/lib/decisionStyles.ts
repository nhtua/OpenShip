const POSITIVE_ACTIONS = new Set([
  'confirm',
  'resume_configuration',
  'continue_execution',
  'continue_next',
  'continue_and_repair',
  'resume-connector',
  'submit_guidance',
])

const NEGATIVE_ACTIONS = new Set([
  'reject',
  'abort',
  'stop_task',
  'dismiss-connector',
  'cancel',
])

/** Return consistent semantic button classes across decision, tool, and connector cards. */
export function decisionButtonClass(action: string): string {
  const base =
    'rounded-md border px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60'
  if (POSITIVE_ACTIONS.has(action)) {
    return `${base} border-emerald-500/30 bg-emerald-500/10 text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300`
  }
  if (NEGATIVE_ACTIONS.has(action)) {
    return `${base} border-destructive/30 bg-destructive/10 text-destructive hover:bg-destructive/20`
  }
  return `${base} border-border bg-muted/40 text-foreground hover:bg-accent`
}
