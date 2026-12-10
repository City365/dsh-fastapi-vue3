<script setup lang="ts">
/**
 * Composer & message attachment gallery — Vue 3 port of `ui-attachment`.
 *
 * Renders a horizontal strip of square image thumbnails (with click-to-open
 * full-screen modal lightbox) and compact file pills with formatted byte sizes
 * and optional remove controls.
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { attachmentUrl } from '@/api/phase4'
import type { DraftAttachment } from '@/stores/interaction'
import Icon from '@/components/common/Icon.vue'

const props = withDefaults(
  defineProps<{
    attachments: DraftAttachment[]
    readonly?: boolean
  }>(),
  {
    readonly: false,
  },
)

const emit = defineEmits<{
  remove: [attachmentId: string]
  retry: [attachmentId: string]
}>()

const lightboxItem = ref<DraftAttachment | null>(null)

function isImageAttachment(item: DraftAttachment): boolean {
  return item.mediaType.toLowerCase().startsWith('image/')
}

function resolveImageSrc(item: DraftAttachment): string {
  if (item.previewUrl) return item.previewUrl
  if (item.url) return item.url
  return attachmentUrl(item.id)
}

function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  const kb = bytes / 1024
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`
  const mb = kb / 1024
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}

const imageAttachments = computed(() => props.attachments.filter(isImageAttachment))
const fileAttachments = computed(() => props.attachments.filter((item) => !isImageAttachment(item)))

function openLightbox(item: DraftAttachment): void {
  lightboxItem.value = item
}

function closeLightbox(): void {
  lightboxItem.value = null
}

function onKeydown(event: KeyboardEvent): void {
  if (lightboxItem.value && event.key === 'Escape') {
    event.stopPropagation()
    closeLightbox()
  }
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div v-if="attachments.length > 0" class="att-gallery" role="list" aria-label="附件列表">
    <div v-if="imageAttachments.length > 0" class="att-strip att-strip--images">
      <div
        v-for="item in imageAttachments"
        :key="item.id"
        class="att-thumb"
        role="listitem"
        :data-uploading="item.uploading || undefined"
      >
        <button
          type="button"
          class="att-thumb__btn"
          :class="{ 'att-thumb__btn--failed': item.failed }"
          :title="item.failed ? `${item.error || '上传失败'}（点击重试）` : `预览图片：${item.filename}`"
          @click="item.failed ? emit('retry', item.id) : openLightbox(item)"
        >
          <img
            class="att-thumb__img"
            :src="resolveImageSrc(item)"
            :alt="item.filename"
            loading="lazy"
          />
          <span v-if="item.uploading" class="att-thumb__overlay" aria-label="正在上传">
            <Icon name="refresh" :size="14" class="att-spin" />
          </span>
          <span v-else-if="item.failed" class="att-thumb__overlay att-thumb__overlay--failed" aria-label="上传失败，点击重试">
            <Icon name="refresh" :size="14" />
          </span>
        </button>

        <button
          v-if="!readonly"
          type="button"
          class="att-thumb__remove"
          :title="`移除 ${item.filename}`"
          :aria-label="`移除 ${item.filename}`"
          @click.stop="emit('remove', item.id)"
        >
          <Icon name="x" :size="11" />
        </button>
      </div>
    </div>

    <div v-if="fileAttachments.length > 0" class="att-strip att-strip--files">
      <div
        v-for="item in fileAttachments"
        :key="item.id"
        class="att-pill"
        role="listitem"
        :title="`${item.filename} (${formatByteSize(item.sizeBytes)})`"
      >
        <Icon
          :name="item.uploading ? 'refresh' : 'file'"
          :size="14"
          class="att-pill__icon"
          :class="{ 'att-spin': item.uploading }"
        />
        <span class="att-pill__name">{{ item.filename }}</span>
        <span class="att-pill__size">{{ formatByteSize(item.sizeBytes) }}</span>
        <button
          v-if="item.failed && !readonly"
          type="button"
          class="att-pill__retry"
          :title="item.error || '上传失败，点击重试'"
          @click="emit('retry', item.id)"
        >
          重试
        </button>
        <span v-else-if="item.localOnly" class="att-pill__local" title="仅本地暂存">本地</span>

        <button
          v-if="!readonly"
          type="button"
          class="att-pill__remove"
          :title="`移除 ${item.filename}`"
          :aria-label="`移除 ${item.filename}`"
          @click="emit('remove', item.id)"
        >
          <Icon name="x" :size="12" />
        </button>
      </div>
    </div>

    <Teleport to="body">
      <div
        v-if="lightboxItem"
        class="att-lightbox"
        role="dialog"
        aria-modal="true"
        :aria-label="`图片预览：${lightboxItem.filename}`"
        @click.self="closeLightbox"
      >
        <div class="att-lightbox__bar">
          <div class="att-lightbox__meta">
            <span class="att-lightbox__name">{{ lightboxItem.filename }}</span>
            <span class="att-lightbox__size">{{ formatByteSize(lightboxItem.sizeBytes) }}</span>
          </div>
          <button
            type="button"
            class="att-lightbox__close"
            title="关闭预览 (Esc)"
            aria-label="关闭预览"
            @click="closeLightbox"
          >
            <Icon name="x" :size="18" />
          </button>
        </div>

        <div class="att-lightbox__stage" @click.self="closeLightbox">
          <img
            class="att-lightbox__img"
            :src="resolveImageSrc(lightboxItem)"
            :alt="lightboxItem.filename"
          />
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.att-gallery {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
}

.att-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  overflow-x: auto;
  padding: 2px 0;
}

.att-strip--files {
  flex-wrap: wrap;
}

.att-thumb {
  position: relative;
  flex: none;
  width: 58px;
  height: 58px;
}

.att-thumb__btn {
  display: block;
  width: 100%;
  height: 100%;
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--dsw-radius-md, 10px);
  background: var(--bg-tool, var(--dsw-alias-bg-module-platform));
  cursor: zoom-in;
  transition:
    border-color var(--transition-fast, 120ms ease),
    transform var(--transition-fast, 120ms ease);
}

.att-thumb__btn:hover {
  border-color: var(--accent, var(--dsw-static-deepseek-450));
}

.att-thumb__btn--failed {
  border-color: var(--danger, var(--dsw-static-red-400));
  cursor: pointer;
}

.att-thumb__img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.att-thumb__overlay {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  border-radius: var(--dsw-radius-md, 10px);
  background: rgb(0 0 0 / 48%);
  color: #ffffff;
}

.att-thumb__overlay--failed {
  background: rgb(220 38 38 / 58%);
}

.att-thumb__remove {
  position: absolute;
  top: -5px;
  right: -5px;
  display: grid;
  place-items: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: 50%;
  background: var(--bg-elevated, var(--dsw-alias-bg-layer-2));
  color: var(--text-secondary, var(--dsw-alias-label-secondary));
  cursor: pointer;
  box-shadow: 0 2px 6px rgb(0 0 0 / 22%);
}

.att-thumb__remove:hover {
  background: var(--danger, var(--dsw-static-red-400));
  border-color: var(--danger, var(--dsw-static-red-400));
  color: #ffffff;
}

.att-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 240px;
  height: 30px;
  padding: 0 8px 0 9px;
  border: 1px solid var(--border-base, var(--dsw-alias-border-l2));
  border-radius: var(--radius-md, 8px);
  background: var(--bg-tool, var(--dsw-alias-card-fill));
  color: var(--text-primary, var(--dsw-alias-label-primary));
  font-size: 12px;
}

.att-pill__icon {
  flex: none;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
}

.att-pill__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.att-pill__size {
  flex: none;
  color: var(--text-muted, var(--dsw-alias-label-caption));
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 11px;
}

.att-pill__local {
  flex: none;
  padding: 0 4px;
  border-radius: var(--radius-xs, 4px);
  background: var(--warning-soft, rgb(245 158 11 / 14%));
  color: var(--warning, var(--dsw-static-amber-400));
  font-size: 10px;
  line-height: 16px;
}

.att-pill__retry {
  flex: none;
  padding: 0 5px;
  border: 0;
  border-radius: var(--radius-xs, 4px);
  background: var(--danger-soft, rgb(220 38 38 / 14%));
  color: var(--danger, var(--dsw-static-red-400));
  font-size: 10px;
  line-height: 16px;
  cursor: pointer;
}

.att-pill__remove {
  display: grid;
  place-items: center;
  flex: none;
  width: 18px;
  height: 18px;
  padding: 0;
  border: none;
  border-radius: var(--radius-xs, 4px);
  background: transparent;
  color: var(--text-muted, var(--dsw-alias-label-tertiary));
  cursor: pointer;
}

.att-pill__remove:hover {
  background: var(--bg-hover, var(--dsw-alias-interactive-bg-hover));
  color: var(--danger, var(--dsw-static-red-400));
}

.att-spin {
  animation: att-rotate 1s linear infinite;
}

@keyframes att-rotate {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}

.att-lightbox {
  position: fixed;
  inset: 0;
  z-index: 2000;
  display: flex;
  flex-direction: column;
  background: var(--dsw-alias-bg-mask-photo, rgb(0 0 0 / 88%));
  backdrop-filter: blur(4px);
}

.att-lightbox__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  color: #ffffff;
}

.att-lightbox__meta {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.att-lightbox__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 14px;
  font-weight: 500;
}

.att-lightbox__size {
  flex: none;
  color: rgb(255 255 255 / 68%);
  font-family: var(--font-mono, var(--ds-font-family-code));
  font-size: 12px;
}

.att-lightbox__close {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  padding: 0;
  border: 1px solid rgb(255 255 255 / 20%);
  border-radius: 50%;
  background: rgb(255 255 255 / 10%);
  color: #ffffff;
  cursor: pointer;
}

.att-lightbox__close:hover {
  background: rgb(255 255 255 / 22%);
}

.att-lightbox__stage {
  display: grid;
  flex: 1;
  place-items: center;
  min-height: 0;
  padding: 8px 24px 28px;
}

.att-lightbox__img {
  max-width: min(92vw, 1280px);
  max-height: calc(100vh - 96px);
  border-radius: var(--dsw-radius-md, 10px);
  object-fit: contain;
  box-shadow: 0 20px 60px rgb(0 0 0 / 55%);
}
</style>
