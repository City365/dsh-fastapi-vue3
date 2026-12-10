<script setup lang="ts">
/**
 * TextShimmer — 1:1 Vue 3 port of DeepSeek Harness `ui-primitives/TextShimmer`.
 *
 * Keeps the base text in its inherited semantic color (tertiary gray in
 * ProcessGroup, deep-diving blue in RunningStatus) while sweeping an inert
 * overlay tinted with `--dsw-alias-label-shimmer`.
 */
withDefaults(
  defineProps<{
    text?: string
    active?: boolean
  }>(),
  {
    text: '正在思考…',
    active: true,
  },
)
</script>

<template>
  <span class="shimmer" :data-shimmer="active || undefined">
    <span class="shimmer__content">
      <span class="shimmer__text"><slot>{{ text }}</slot></span>
    </span>
    <span v-if="active" class="shimmer__decoration" aria-hidden="true">
      <span class="shimmer__sweep">
        <span class="shimmer__content shimmer__highlight">
          <span class="shimmer__text"><slot>{{ text }}</slot></span>
        </span>
      </span>
    </span>
  </span>
</template>

<style scoped>
/* 1:1 port of ui-primitives/TextShimmer.module.css */
.shimmer {
  position: relative;
  display: inline-grid;
  width: max-content;
  max-width: 100%;
  min-width: 0;
  vertical-align: top;
  color: inherit;
}

.shimmer__content {
  display: flex;
  align-items: center;
  min-width: 0;
}

.shimmer__text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: inherit;
}

.shimmer__decoration {
  position: absolute;
  inset: 0;
  overflow: clip;
  pointer-events: none;
  user-select: none;
}

.shimmer__sweep {
  position: absolute;
  inset: 0;
  overflow: hidden;
  color: var(--dsw-alias-label-shimmer, color-mix(in srgb, currentColor 45%, transparent));
  -webkit-mask-image: linear-gradient(105deg, transparent 0%, black 40% 60%, transparent 100%);
  mask-image: linear-gradient(105deg, transparent 0%, black 40% 60%, transparent 100%);
  transform: translateX(-100%);
  animation-name: dsh-row-shimmer-sweep;
}

.shimmer__sweep * {
  color: inherit !important;
}

.shimmer__highlight {
  width: 100%;
  height: 100%;
  transform: translateX(100%);
  animation-name: dsh-row-shimmer-highlight;
}

.shimmer__sweep,
.shimmer__highlight {
  animation-duration: 1.5s;
  animation-delay: 0.3s;
  animation-timing-function: steps(48, end);
  animation-iteration-count: infinite;
}

@keyframes dsh-row-shimmer-sweep {
  0% {
    transform: translateX(-100%);
  }
  66.6667%,
  100% {
    transform: translateX(100%);
  }
}

@keyframes dsh-row-shimmer-highlight {
  0% {
    transform: translateX(100%);
  }
  66.6667%,
  100% {
    transform: translateX(-100%);
  }
}

@media (prefers-reduced-motion: reduce) {
  .shimmer__decoration {
    display: none;
  }

  .shimmer__sweep,
  .shimmer__highlight {
    animation: none;
  }
}
</style>
