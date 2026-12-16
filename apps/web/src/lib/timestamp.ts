export type TimestampInstant = [number, number]

const TIMESTAMP_PATTERN =
  /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.(\d{1,9}))?(?:(Z|z)|([+-])(\d{2}):?(\d{2}))?$/

/**
 * Parses an ISO-8601 timestamp into `[epochSeconds, microseconds]`.
 *
 * Naive timestamps (missing `Z` or `±HH:MM`, such as historical `messages` and
 * `events` columns) are interpreted as UTC rather than browser local time so
 * they compare consistently against timezone-aware `tool_operations` records.
 */
export function timestampInstant(value: string | null | undefined): TimestampInstant | null {
  const match = value ? TIMESTAMP_PATTERN.exec(value) : null
  if (!match) return null
  const epochMs = Date.UTC(
    Number(match[1]), Number(match[2]) - 1, Number(match[3]),
    Number(match[4]), Number(match[5]), Number(match[6] ?? '0'),
  )
  const offsetSign = match[9] === '-' ? -1 : 1
  const offsetSeconds = match[9] ? offsetSign * (Number(match[10]) * 3600 + Number(match[11]) * 60) : 0
  return [Math.floor(epochMs / 1000) - offsetSeconds, Number((match[7] ?? '0').padEnd(6, '0').slice(0, 6))]
}

export function compareInstants(
  left: TimestampInstant | null | undefined,
  right: TimestampInstant | null | undefined,
): number {
  if (!left || !right) return left ? 1 : right ? -1 : 0
  if (left[0] !== right[0]) return left[0] < right[0] ? -1 : 1
  if (left[1] !== right[1]) return left[1] < right[1] ? -1 : 1
  return 0
}

/** Compares two timestamps chronologically, sorting unparseable values first. */
export function compareTimestamps(
  left: string | null | undefined,
  right: string | null | undefined,
): number {
  return compareInstants(timestampInstant(left), timestampInstant(right))
}
