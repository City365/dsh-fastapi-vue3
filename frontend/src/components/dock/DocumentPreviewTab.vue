<script setup lang="ts">
/**
 * Bounded document preview tab — Vue 3 port of DeepSeek Harness
 * `ui-sidebar-documentpreview`.
 *
 * Reads workspace files via `readWorkspaceFile()`, supports Code / Preview mode
 * switching for Markdown and HTML, syntax highlighting via `highlight.js`,
 * line numbers with target line highlight & auto-scroll, image preview via
 * `dataUrl`, copy path & copy content controls, and incremental pagination.
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import hljs from 'highlight.js/lib/common'
import { readWorkspaceFile, type WorkspaceFileResponse } from '@/api/workspace'
import { enhanceMarkdown, handleMarkdownClick, renderMarkdown } from '@/utils/markdown'
import Icon from '@/components/common/Icon.vue'

const PAGE_LIMIT = 400

const props = withDefaults(
  defineProps<{
    sessionId: string
    path: string
    line?: number
    revealNonce?: number
  }>(),
  {
    line: undefined,
    revealNonce: undefined,
  },
)

const file = ref<WorkspaceFileResponse | null>(null)
const contentText = ref('')
const loadedLines = ref(0)
const loading = ref(false)
const loadingMore = ref(false)
const error = ref<string | null>(null)
const viewMode = ref<'code' | 'preview'>('code')
const selectedLine = ref<number | null>(null)
const copiedPath = ref(false)
const copiedContent = ref(false)

const codeScroller = ref<HTMLElement | null>(null)
const markdownHost = ref<HTMLElement | null>(null)

let activeController: AbortController | null = null

const lowerPath = computed(() => (file.value?.relPath ?? props.path).toLowerCase())

const isMarkdown = computed(() =>
  lowerPath.value.endsWith('.md') || lowerPath.value.endsWith('.markdown') || lowerPath.value.endsWith('.mdx'),
)

const isHtml = computed(() =>
  lowerPath.value.endsWith('.html') || lowerPath.value.endsWith('.htm'),
)

function lineCountOf(res: WorkspaceFileResponse): number {
  if (Array.isArray(res.lines)) return res.lines.length
  if (typeof res.lines === 'number') return res.lines
  return res.content ? res.content.split('\n').length : 0
}

function textContentOf(res: WorkspaceFileResponse): string {
  if (typeof res.content === 'string') return res.content
  if (Array.isArray(res.lines)) return res.lines.map((item) => item.text).join('\n')
  return ''
}

const isSvg = computed(() => lowerPath.value.endsWith('.svg'))

const supportsPreview = computed(() => !file.value?.binary && (isMarkdown.value || isHtml.value || (isSvg.value && Boolean(file.value?.dataUrl))))

const isImage = computed(() =>
  Boolean(file.value?.binary && file.value?.dataUrl && (file.value.mimeType?.startsWith('image/') ?? true)),
)

const hasMoreLines = computed(() => {
  if (!file.value || file.value.binary) return false
  return loadedLines.value < file.value.totalLines
})

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

/**
 * Split syntax-highlighted HTML across line breaks while closing/reopening
 * any spanning `<span class="...">` elements so every line is valid markup.
 */
function splitHighlightedLines(html: string): string[] {
  const rawLines = html.split('\n')
  const openTags: string[] = []
  const output: string[] = []

  for (const line of rawLines) {
    const prefix = openTags.join('')
    const tagRegex = /<\/?span\b[^>]*>/g
    let match: RegExpExecArray | null
    while ((match = tagRegex.exec(line)) !== null) {
      const token = match[0]
      if (token.startsWith('</')) {
        openTags.pop()
      } else {
        openTags.push(token)
      }
    }
    const suffix = '</span>'.repeat(openTags.length)
    output.push(`${prefix}${line}${suffix}`)
  }

  return output
}

function resolveHljsLanguage(lang: string | null | undefined, pathValue: string): string | null {
  const candidates: string[] = []
  if (lang && lang.trim() !== '') candidates.push(lang.trim().toLowerCase())
  const dot = pathValue.lastIndexOf('.')
  if (dot !== -1) {
    const ext = pathValue.slice(dot + 1).toLowerCase()
    const extMap: Record<string, string> = {
      ts: 'typescript',
      tsx: 'typescript',
      mts: 'typescript',
      cts: 'typescript',
      js: 'javascript',
      jsx: 'javascript',
      mjs: 'javascript',
      cjs: 'javascript',
      vue: 'xml',
      py: 'python',
      sh: 'bash',
      zsh: 'bash',
      yml: 'yaml',
      md: 'markdown',
      rs: 'rust',
      rb: 'ruby',
    }
    candidates.push(extMap[ext] ?? ext)
  }
  for (const candidate of candidates) {
    if (hljs.getLanguage(candidate)) return candidate
  }
  return null
}

interface RenderedLine {
  number: number
  html: string
}

const highlightedLines = computed<RenderedLine[]>(() => {
  if (!file.value || file.value.binary) return []
  const text = contentText.value
  const startOffset = Math.max(1, file.value.offset || 1)
  if (text === '') return []

  const lang = resolveHljsLanguage(file.value.language, file.value.relPath || props.path)
  let htmlLines: string[]
  try {
    const highlighted = lang !== null
      ? hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
      : escapeHtml(text)
    htmlLines = splitHighlightedLines(highlighted)
  } catch {
    htmlLines = text.split('\n').map(escapeHtml)
  }

  return htmlLines.map((html, idx) => ({
    number: startOffset + idx,
    html: html === '' ? ' ' : html,
  }))
})

const renderedMarkdownHtml = computed(() => {
  if (!isMarkdown.value || viewMode.value !== 'preview') return ''
  return renderMarkdown(contentText.value)
})

function formatSize(bytes: number | undefined): string {
  if (bytes === undefined || !Number.isFinite(bytes)) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

async function scrollToLine(targetLine: number | undefined): Promise<void> {
  if (targetLine === undefined || targetLine <= 0) return
  selectedLine.value = targetLine
  viewMode.value = 'code'
  await nextTick()
  const container = codeScroller.value
  if (!container) return
  const row = container.querySelector<HTMLElement>(`[data-line="${targetLine}"]`)
  row?.scrollIntoView({ block: 'center', behavior: 'smooth' })
}

async function loadFile(initial = true): Promise<void> {
  if (!props.sessionId || !props.path) return
  if (activeController !== null) activeController.abort()
  const controller = new AbortController()
  activeController = controller

  if (initial) {
    loading.value = true
    error.value = null
  } else {
    loadingMore.value = true
  }

  try {
    const targetOffset = initial
      ? props.line && props.line > PAGE_LIMIT
        ? Math.max(1, props.line - 80)
        : 1
      : (file.value?.offset ?? 1) + loadedLines.value

    const res = await readWorkspaceFile(props.sessionId, props.path, targetOffset, PAGE_LIMIT, controller.signal)
    if (controller.signal.aborted) return

    if (initial) {
      file.value = res
      contentText.value = textContentOf(res)
      loadedLines.value = lineCountOf(res)
      viewMode.value = !res.binary && isMarkdown.value && props.line === undefined ? 'preview' : 'code'
      if (props.line !== undefined) {
        void scrollToLine(props.line)
      }
    } else if (file.value !== null) {
      const chunk = textContentOf(res)
      contentText.value = contentText.value === '' ? chunk : `${contentText.value}\n${chunk}`
      loadedLines.value += lineCountOf(res)
      file.value = {
        ...file.value,
        totalLines: res.totalLines,
        truncated: res.truncated,
      }
    }
  } catch (err) {
    if (controller.signal.aborted) return
    error.value = err instanceof Error ? err.message : '读取文件失败'
  } finally {
    if (activeController === controller) {
      activeController = null
      loading.value = false
      loadingMore.value = false
    }
  }
}

async function copyText(text: string, which: 'path' | 'content'): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    if (which === 'path') {
      copiedPath.value = true
      window.setTimeout(() => { copiedPath.value = false }, 1400)
    } else {
      copiedContent.value = true
      window.setTimeout(() => { copiedContent.value = false }, 1400)
    }
  } catch {
    // Clipboard unavailable.
  }
}

watch(
  [() => props.sessionId, () => props.path],
  () => {
    selectedLine.value = props.line ?? null
    void loadFile(true)
  },
  { immediate: true },
)

watch(
  [() => props.line, () => props.revealNonce],
  ([nextLine]) => {
    if (nextLine === undefined || file.value === null) return
    const start = file.value.offset || 1
    const end = start + loadedLines.value - 1
    if (nextLine < start || nextLine > end) {
      void loadFile(true)
    } else {
      void scrollToLine(nextLine)
    }
  },
)

watch(
  [renderedMarkdownHtml, viewMode],
  async () => {
    if (viewMode.value === 'preview' && isMarkdown.value) {
      await nextTick()
      enhanceMarkdown(markdownHost.value)
    }
  },
)

onBeforeUnmount(() => {
  if (activeController !== null) activeController.abort()
})
</script>

<template>
  <div class="doc-tab" data-document-preview>
    <header class="doc-tab__header">
      <div class="doc-tab__path-wrap">
        <span class="doc-tab__path ellipsis" :title="file?.path ?? path">{{ file?.relPath ?? path }}</span>
        <span v-if="file" class="doc-tab__badge">
          {{ file.language || (file.binary ? (file.mimeType || 'binary') : 'text') }}
        </span>
        <span v-if="file" class="doc-tab__meta">{{ formatSize(file.sizeBytes) }}</span>
      </div>

      <div class="doc-tab__controls">
        <div v-if="supportsPreview" class="doc-tab__segment" role="tablist" aria-label="视图模式">
          <button
            type="button"
            class="doc-tab__seg-btn"
            role="tab"
            :aria-selected="viewMode === 'code'"
            :class="{ 'is-active': viewMode === 'code' }"
            @click="viewMode = 'code'"
          >
            代码
          </button>
          <button
            type="button"
            class="doc-tab__seg-btn"
            role="tab"
            :aria-selected="viewMode === 'preview'"
            :class="{ 'is-active': viewMode === 'preview' }"
            @click="viewMode = 'preview'"
          >
            预览
          </button>
        </div>

        <button
          type="button"
          class="doc-tab__btn"
          :title="copiedPath ? '已复制路径' : '复制路径'"
          @click="copyText(file?.relPath ?? path, 'path')"
        >
          <Icon :name="copiedPath ? 'check' : 'copy'" :size="12" />
          <span>{{ copiedPath ? '已复制' : '路径' }}</span>
        </button>

        <button
          v-if="file && !file.binary"
          type="button"
          class="doc-tab__btn"
          :title="copiedContent ? '已复制内容' : '复制内容'"
          @click="copyText(contentText, 'content')"
        >
          <Icon :name="copiedContent ? 'check' : 'file'" :size="12" />
          <span>{{ copiedContent ? '已复制' : '内容' }}</span>
        </button>

        <button
          type="button"
          class="doc-tab__icon-btn"
          title="重新加载文件"
          :disabled="loading"
          @click="loadFile(true)"
        >
          <Icon name="refresh" :size="13" />
        </button>
      </div>
    </header>

    <div v-if="loading" class="doc-tab__state">
      正在载入文件…
    </div>

    <div v-else-if="error !== null" class="doc-tab__error" role="alert">
      <Icon name="warning" :size="15" />
      <span>{{ error }}</span>
    </div>

    <div v-else-if="file === null" class="doc-tab__state">
      未选择文件
    </div>

    <div v-else-if="isImage && file.dataUrl" class="doc-tab__image-stage">
      <img :src="file.dataUrl" :alt="file.relPath" class="doc-tab__image" />
    </div>

    <div v-else-if="file.binary" class="doc-tab__state">
      <Icon name="file" :size="24" />
      <p>二进制文件暂不支持文本预览（{{ file.mimeType || 'application/octet-stream' }}，{{ formatSize(file.sizeBytes) }}）。</p>
    </div>

    <div
      v-else-if="viewMode === 'preview' && isMarkdown"
      ref="markdownHost"
      class="doc-tab__markdown markdown-body"
      v-html="renderedMarkdownHtml"
      @click="handleMarkdownClick"
    />

    <iframe
      v-else-if="viewMode === 'preview' && isHtml"
      class="doc-tab__iframe"
      sandbox=""
      :title="file.relPath"
      :srcdoc="contentText"
    />

    <div v-else-if="viewMode === 'preview' && isSvg && file.dataUrl" class="doc-tab__image-stage">
      <img :src="file.dataUrl" :alt="file.relPath" class="doc-tab__image" />
    </div>

    <div v-else ref="codeScroller" class="doc-tab__code-wrap">
      <table class="doc-code" role="grid">
        <tbody>
          <tr
            v-for="row in highlightedLines"
            :key="row.number"
            class="doc-code__row"
            :class="{ 'is-target': selectedLine === row.number }"
            :data-line="row.number"
          >
            <td class="doc-code__num">
              <button
                type="button"
                class="doc-code__line-btn"
                @click="selectedLine = row.number"
              >
                {{ row.number }}
              </button>
            </td>
            <td class="doc-code__cell"><code class="hljs" v-html="row.html" /></td>
          </tr>
        </tbody>
      </table>

      <div v-if="hasMoreLines" class="doc-tab__more">
        <span>已显示 {{ loadedLines }} / {{ file.totalLines }} 行</span>
        <button
          type="button"
          class="doc-tab__more-btn"
          :disabled="loadingMore"
          @click="loadFile(false)"
        >
          {{ loadingMore ? '加载中…' : '加载更多行' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.doc-tab {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--dsw-alias-bg-base, var(--bg-base));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.doc-tab__header {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 7px 12px;
  border-bottom: 0.5px solid var(--dsw-alias-border-l2, var(--border-subtle));
  background: var(--dsw-alias-markdown-code-block-banner, var(--bg-panel));
}

.doc-tab__path-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.doc-tab__path {
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 12px;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.doc-tab__badge {
  flex: none;
  padding: 1px 6px;
  border-radius: var(--dsw-radius-xs, 4px);
  background: var(--dsw-alias-markdown-tag, var(--bg-surface));
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
}

.doc-tab__meta {
  flex: none;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: 10.5px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.doc-tab__controls {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
}

.doc-tab__segment {
  display: inline-flex;
  padding: 2px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-markdown-code-segment-unselected, var(--bg-sunken));
}

.doc-tab__seg-btn {
  height: 22px;
  padding: 0 9px;
  border-radius: 6px;
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 11.5px;
  cursor: pointer;
}

.doc-tab__seg-btn.is-active {
  background: var(--dsw-alias-markdown-code-segment-selected, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-weight: 500;
}

.doc-tab__btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 8px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  font-size: 11.5px;
  cursor: pointer;
}

.doc-tab__btn:hover {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.doc-tab__icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: var(--dsw-radius-xs, 4px);
  border: none;
  background: transparent;
  color: var(--dsw-alias-label-secondary, var(--text-secondary));
  cursor: pointer;
}

.doc-tab__icon-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.doc-tab__state {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 28px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
  font-size: 13px;
  text-align: center;
}

.doc-tab__error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 14px;
  padding: 10px 12px;
  border-radius: var(--dsw-radius-sm, 8px);
  background: var(--dsw-alias-interactive-bg-hover-danger, var(--danger-soft));
  color: var(--dsw-alias-state-error-primary, var(--danger));
  font-size: 12.5px;
}

.doc-tab__image-stage {
  flex: 1;
  min-height: 0;
  overflow: auto;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: var(--dsw-alias-bg-document-preview, var(--bg-sunken));
}

.doc-tab__image {
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
  border-radius: var(--dsw-radius-sm, 8px);
  box-shadow: 0 4px 18px rgb(0 0 0 / 16%);
}

.doc-tab__markdown {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 18px 22px 28px;
  font-size: var(--dsh-content-font-size, 14px);
  line-height: 1.72;
}

.doc-tab__iframe {
  flex: 1;
  min-height: 0;
  width: 100%;
  border: none;
  background: #fff;
}

.doc-tab__code-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
  background: var(--dsw-alias-markdown-code-block, var(--bg-code));
}

.doc-code {
  width: 100%;
  border-collapse: collapse;
  font-family: var(--ds-font-family-code, var(--font-mono));
  font-size: var(--dsh-code-font-size, 12px);
  line-height: 1.62;
  tab-size: 2;
}

.doc-code__row.is-target {
  background: color-mix(
    in srgb,
    var(--dsw-alias-brand-primary-new-colorprimary-new-color, var(--accent)) 16%,
    transparent
  );
}

.doc-code__num {
  width: 1%;
  min-width: 44px;
  padding: 0 10px 0 8px;
  text-align: right;
  vertical-align: top;
  user-select: none;
  border-right: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
}

.doc-code__line-btn {
  border: none;
  background: transparent;
  padding: 0;
  color: var(--dsw-alias-label-caption, var(--text-muted));
  font: inherit;
  cursor: pointer;
}

.doc-code__row.is-target .doc-code__line-btn {
  color: var(--dsw-alias-brand-primary-new-colorprimary-new-color, var(--accent-text));
  font-weight: 600;
}

.doc-code__cell {
  padding: 0 14px;
  white-space: pre;
  color: var(--dsw-alias-label-primary, var(--text-primary));
}

.doc-code__cell .hljs {
  background: transparent;
  padding: 0;
  font: inherit;
}

.doc-tab__more {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 12px;
  border-top: 0.5px solid var(--dsw-alias-border-l1, var(--border-subtle));
  font-size: 12px;
  color: var(--dsw-alias-label-tertiary, var(--text-muted));
}

.doc-tab__more-btn {
  height: 26px;
  padding: 0 12px;
  border-radius: var(--dsw-radius-sm, 8px);
  border: 0.5px solid var(--dsw-alias-border-l2, var(--border-base));
  background: var(--dsw-alias-button-floating-fill, var(--bg-elevated));
  color: var(--dsw-alias-label-primary, var(--text-primary));
  font-size: 12px;
  cursor: pointer;
}

.doc-tab__more-btn:hover:not(:disabled) {
  background: var(--dsw-alias-interactive-bg-hover, var(--bg-hover));
}

.ellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
