/**
 * Markdown → sanitized HTML.
 *
 * Replaces the React client's `MarkdownText` primitive: `marked` renders, a
 * custom code renderer adds the copy-bar around every fence, and DOMPurify
 * scrubs the result. Highlighting happens in the component after injection so
 * the sanitizer never has to understand `hljs` markup.
 */
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/common'
import { Marked, type Tokens } from 'marked'

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

const marked = new Marked({ gfm: true, breaks: true })

marked.use({
  renderer: {
    code(token: Tokens.Code): string {
      const info = (token.lang ?? '').trim()
      const lang = info.split(/\s+/)[0] ?? ''
      const languageClass = lang === '' ? '' : ` class="language-${escapeHtml(lang)}"`
      return [
        '<div class="code-block">',
        '<div class="code-block__bar">',
        `<span>${escapeHtml(lang === '' ? 'text' : lang)}</span>`,
        '<button type="button" class="code-copy" data-code-copy>复制</button>',
        '</div>',
        `<pre><code${languageClass}>${escapeHtml(token.text)}</code></pre>`,
        '</div>',
      ].join('')
    },
  },
})

/** Render one Markdown source string into sanitized HTML. */
export function renderMarkdown(source: string): string {
  if (source.trim() === '') return ''
  const html = marked.parse(source, { async: false }) as string
  return DOMPurify.sanitize(html, {
    ADD_ATTR: ['target', 'rel', 'data-code-copy'],
    FORBID_TAGS: ['style', 'script', 'iframe', 'form', 'input'],
  })
}

/**
 * Post-process an injected Markdown root: highlight fences, make links leave
 * the page safely, and wire the per-block copy buttons.
 */
export function enhanceMarkdown(root: HTMLElement | null): void {
  if (root === null) return
  for (const anchor of root.querySelectorAll('a[href]')) {
    anchor.setAttribute('target', '_blank')
    anchor.setAttribute('rel', 'noreferrer noopener')
  }
  for (const code of root.querySelectorAll<HTMLElement>('pre > code')) {
    if (code.dataset.highlighted === 'yes') continue
    try {
      hljs.highlightElement(code)
      code.dataset.highlighted = 'yes'
    } catch {
      // A fence the highlighter cannot parse stays plain text.
    }
  }
}

/**
 * Handle one click inside a rendered Markdown root: copy buttons only.
 * @returns whether the click belonged to a copy control.
 */
export async function handleMarkdownClick(event: MouseEvent): Promise<boolean> {
  const target = event.target
  if (!(target instanceof HTMLElement)) return false
  const button = target.closest<HTMLElement>('[data-code-copy]')
  if (button === null) return false
  const block = button.closest('.code-block')
  const code = block?.querySelector('code')
  const text = code?.textContent ?? ''
  try {
    await navigator.clipboard.writeText(text)
    button.textContent = '已复制'
  } catch {
    button.textContent = '复制失败'
  }
  window.setTimeout(() => {
    button.textContent = '复制'
  }, 1400)
  return true
}

/**
 * First line of a reasoning block, used for the collapsed summary.
 * @param text - the complete reasoning text.
 * @returns the first line, trimmed.
 */
export function firstLine(text: string): string {
  const newline = text.indexOf('\n')
  return (newline === -1 ? text : text.slice(0, newline)).trim()
}

/**
 * First line of the latest completed paragraph — the streaming summary the
 * React client advances once a paragraph closes.
 * @param text - the reasoning text received so far.
 * @returns the latest non-empty first line, or `''`.
 */
export function latestParagraphFirstLine(text: string): string {
  let summary = ''
  let paragraphStart = 0
  const separator = /\r?\n(?:[\t ]*\r?\n)+/g
  for (;;) {
    const next = separator.exec(text)
    const paragraphEnd = next === null ? text.length : next.index + next[0].indexOf('\n')
    const newline = text.indexOf('\n', paragraphStart)
    if (newline !== -1 && newline <= paragraphEnd) {
      const candidate = text.slice(paragraphStart, newline).trim()
      if (candidate !== '') summary = candidate
    }
    if (next === null) return summary
    paragraphStart = next.index + next[0].length
  }
}
