/** Display formatters shared by the sidebar, chat rows, and stats pills. */

/** Compact token count: 999 → `999`, 1234 → `1.2k`, 1234567 → `1.2M`. */
export function formatTokens(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  if (Math.abs(value) < 1000) return String(Math.round(value))
  if (Math.abs(value) < 1_000_000) return `${trimZero(value / 1000)}k`
  return `${trimZero(value / 1_000_000)}M`
}

/** Exact count with thousands separators, for tooltips. */
export function formatExact(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return Math.round(value).toLocaleString('en-US')
}

function trimZero(value: number): string {
  const fixed = value >= 100 ? value.toFixed(0) : value.toFixed(1)
  return fixed.replace(/\.0$/, '')
}

/** `45.2s` under a minute, `2m42s` from there on. */
export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return '—'
  const seconds = ms / 1000
  if (seconds < 60) return `${Math.round(seconds * 10) / 10}s`
  const whole = Math.round(seconds)
  return `${Math.floor(whole / 60)}m${String(whole % 60).padStart(2, '0')}s`
}

/** Wall-clock `HH:MM` in the reader's timezone. */
export function formatClock(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return ''
  return new Date(ms).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** Full local timestamp for tooltips. */
export function formatDate(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return ''
  return new Date(ms).toLocaleString('zh-CN', { hour12: false })
}

/** Sidebar-appropriate relative time. */
export function formatRelative(ms: number | null | undefined, now = Date.now()): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return ''
  const delta = Math.max(0, now - ms)
  const minute = 60_000
  const hour = 60 * minute
  const day = 24 * hour
  if (delta < minute) return '刚刚'
  if (delta < hour) return `${Math.floor(delta / minute)} 分钟前`
  if (delta < day) return `${Math.floor(delta / hour)} 小时前`
  if (delta < 2 * day) return '昨天'
  if (delta < 7 * day) return `${Math.floor(delta / day)} 天前`
  return new Date(ms).toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
}

/** Cache-hit share of billed prompt tokens, or `—` when nothing was billed. */
export function formatCacheHitPercent(hit: number | null | undefined, billed: number | null | undefined): string {
  if (!hit || !billed || billed <= 0) return '—'
  const ratio = (hit / billed) * 100
  if (ratio >= 99.95) return '100%'
  return `${ratio < 10 ? ratio.toFixed(1) : Math.round(ratio)}%`
}
