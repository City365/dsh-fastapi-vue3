/**
 * 1:1 Global Shortcut Registry mirroring `@deepseek-ai/dsh-client-shortcuts`.
 *
 * Registers named commands with platform-aware `Mod` (`⌘` on macOS, `Ctrl` on
 * Windows/Linux), yields cleanly to terminal canvases and modal dialogs, and
 * exposes the catalog for tooltips and the Settings shortcut reference.
 */
import { computed, reactive } from 'vue'

export interface ShortcutCommand {
  id: string
  label: string
  /** Normalized binding like `Mod+B`, `Mod+N`, `Mod+,`, `Mod+Shift+\\`. */
  binding: string
  category?: string
  allowInInput?: boolean
  handler: (event: KeyboardEvent) => void
}

const isMac =
  typeof navigator !== 'undefined' && /mac|iphone|ipad|ipod/i.test(navigator.platform || navigator.userAgent)

const commands = reactive(new Map<string, ShortcutCommand>())

export function formatShortcut(binding: string): string {
  return binding
    .split('+')
    .map((part) => {
      if (part === 'Mod') return isMac ? '⌘' : 'Ctrl'
      if (part === 'Shift') return isMac ? '⇧' : 'Shift'
      if (part === 'Alt') return isMac ? '⌥' : 'Alt'
      return part.length === 1 ? part.toUpperCase() : part
    })
    .join(isMac ? '' : '+')
}

function matchesEvent(binding: string, event: KeyboardEvent): boolean {
  const parts = binding.split('+')
  const key = parts[parts.length - 1]?.toLowerCase() ?? ''
  const needMod = parts.includes('Mod')
  const needShift = parts.includes('Shift')
  const needAlt = parts.includes('Alt')

  const hasMod = isMac ? event.metaKey : event.ctrlKey
  const wrongMod = isMac ? event.ctrlKey : event.metaKey
  if (hasMod !== needMod || wrongMod) return false
  if (event.shiftKey !== needShift) return false
  if (event.altKey !== needAlt) return false
  return event.key.toLowerCase() === key
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  if (target.closest('[data-terminal-surface]')) return true
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

export function registerShortcut(command: ShortcutCommand): () => void {
  commands.set(command.id, command)
  return () => {
    if (commands.get(command.id) === command) commands.delete(command.id)
  }
}

let listenerInstalled = false

export function initShortcuts(): () => void {
  if (listenerInstalled || typeof window === 'undefined') return () => {}
  listenerInstalled = true
  const onKeydown = (event: KeyboardEvent): void => {
    if (event.defaultPrevented || event.isComposing) return
    const editable = isEditableTarget(event.target)
    for (const cmd of commands.values()) {
      if (!matchesEvent(cmd.binding, event)) continue
      if (editable && !cmd.allowInInput) continue
      event.preventDefault()
      cmd.handler(event)
      return
    }
  }
  window.addEventListener('keydown', onKeydown)
  return () => {
    window.removeEventListener('keydown', onKeydown)
    listenerInstalled = false
  }
}

export function useShortcuts() {
  return {
    commands: computed(() => Array.from(commands.values())),
    register: registerShortcut,
    format: formatShortcut,
    bindingOf(id: string): string | null {
      const cmd = commands.get(id)
      return cmd ? formatShortcut(cmd.binding) : null
    },
  }
}
