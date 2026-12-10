/**
 * 1:1 Responsive breakpoints and device-class observables mirroring
 * `@deepseek-ai/dsh-client-ui-responsive`.
 */
import { computed, reactive } from 'vue'

const state = reactive({
  width: typeof window !== 'undefined' ? window.innerWidth : 1280,
  coarsePointer: false,
  reducedMotion: false,
})

let installed = false

export function initResponsive(): () => void {
  if (installed || typeof window === 'undefined') return () => {}
  installed = true

  const coarseMql = window.matchMedia?.('(pointer: coarse)') ?? null
  const motionMql = window.matchMedia?.('(prefers-reduced-motion: reduce)') ?? null

  const sync = (): void => {
    state.width = window.innerWidth
    state.coarsePointer = Boolean(coarseMql?.matches)
    state.reducedMotion = Boolean(motionMql?.matches)
  }
  sync()

  window.addEventListener('resize', sync, { passive: true })
  coarseMql?.addEventListener?.('change', sync)
  motionMql?.addEventListener?.('change', sync)

  return () => {
    window.removeEventListener('resize', sync)
    coarseMql?.removeEventListener?.('change', sync)
    motionMql?.removeEventListener?.('change', sync)
    installed = false
  }
}

export function useResponsive() {
  return {
    viewportWidth: computed(() => state.width),
    /** Drawer mode below 768px (matches ui-layout). */
    isMobile: computed(() => state.width < 768),
    /** Auto-collapse sidebar below 1024px (matches ui-layout). */
    isCompact: computed(() => state.width < 1024),
    isCoarsePointer: computed(() => state.coarsePointer),
    reducedMotion: computed(() => state.reducedMotion),
  }
}
