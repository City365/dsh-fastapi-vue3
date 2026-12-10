/**
 * Two-stage content-sized responsive collapse for the composer control row.
 *
 * Port of DeepSeek Harness `ui-conversation/skeleton/control-row-layout.ts`
 * combined with `ui-permission-presets/PermissionSelect.module.css`:
 *
 * 1. Stage 1 (`data-model-compact`): when expanded controls cannot share one
 *    line, collapse the model selector text to its compact Models icon first.
 * 2. Stage 2 (`data-perm-compact`): when the row still cannot fit after
 *    collapsing the model selector (or shrinks into the narrow floor), hide
 *    the permission label text too while keeping both controls icon-only.
 */
const PERM_COMPACT_FLOOR_PX = 360

function rowDemand(row: HTMLElement, style: CSSStyleDeclaration): number {
  const widths = Array.from(row.children, (child) => child.getBoundingClientRect().width).filter(
    (width) => width > 0,
  )
  const gap = parseFloat(style.columnGap) || 0
  return widths.reduce((sum, width) => sum + width, 0) + Math.max(0, widths.length - 1) * gap
}

/**
 * Observe a composer toolbar row and toggle `data-model-compact` / `data-perm-compact`
 * monotonically as available width shrinks or labels change.
 */
export function observeControlRow(row: HTMLElement): () => void {
  const measure = (): void => {
    row.removeAttribute('data-model-compact')
    row.removeAttribute('data-perm-compact')
    const style = getComputedStyle(row)
    const available =
      row.getBoundingClientRect().width -
      (parseFloat(style.paddingLeft) || 0) -
      (parseFloat(style.paddingRight) || 0)
    if (available <= 0) return

    const neededExpanded = rowDemand(row, style)
    const modelCompact = neededExpanded > available || available <= PERM_COMPACT_FLOOR_PX
    if (!modelCompact) return

    row.setAttribute('data-model-compact', '')

    const neededAfterModel = rowDemand(row, style)
    if (neededAfterModel > available || available <= PERM_COMPACT_FLOOR_PX) {
      row.setAttribute('data-perm-compact', '')
    }
  }

  let frame: number | undefined
  const schedule = (): void => {
    if (frame !== undefined) return
    frame = requestAnimationFrame(() => {
      frame = undefined
      measure()
    })
  }

  const resize = new ResizeObserver(schedule)
  resize.observe(row)
  for (const child of row.children) resize.observe(child)

  const mutation = new MutationObserver(measure)
  mutation.observe(row, {
    subtree: true,
    childList: true,
    characterData: true,
    attributes: true,
    attributeFilter: ['hidden'],
  })

  const fonts = document.fonts
  fonts?.addEventListener?.('loadingdone', measure)
  measure()

  return () => {
    if (frame !== undefined) cancelAnimationFrame(frame)
    resize.disconnect()
    mutation.disconnect()
    fonts?.removeEventListener?.('loadingdone', measure)
  }
}
