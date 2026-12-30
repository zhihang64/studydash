<script setup lang="ts">
/**
 * 原地重登弹窗：在总览报错条或账号行直接一键重登失效账号，
 * 自动带入 platform 与 label，省去来回切页重选平台、重填备注。
 */
import { onBeforeUnmount, watch } from 'vue'

import LoginPanel from './LoginPanel.vue'

const props = defineProps<{
  open: boolean
  platform?: string
  label?: string
}>()

const emit = defineEmits<{ close: [] }>()

function onKeydown(event: KeyboardEvent): void {
  if (props.open && event.key === 'Escape') emit('close')
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) window.addEventListener('keydown', onKeydown)
    else window.removeEventListener('keydown', onKeydown)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div v-if="open" class="relogin" role="dialog" aria-modal="true" aria-label="重新登录账号">
    <div class="relogin__backdrop" @click="emit('close')" />
    <div class="relogin__box">
      <div class="relogin__bar">
        <strong>快速重新登录</strong>
        <button type="button" class="btn btn--ghost btn--sm" @click="emit('close')">关闭</button>
      </div>
      <LoginPanel
        :initial-platform="platform || 'chaoxing'"
        :initial-label="label || ''"
        stay-on-done
        @done="emit('close')"
      />
    </div>
  </div>
</template>

<style scoped>
.relogin {
  position: fixed;
  inset: 0;
  z-index: var(--z-modal);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--s-4);
}

.relogin__backdrop {
  position: absolute;
  inset: 0;
  background: var(--overlay);
}

.relogin__box {
  position: relative;
  width: min(42rem, 100%);
  max-height: 88vh;
  overflow-y: auto;
  border-radius: var(--r-lg);
  box-shadow: var(--shadow-4);
}

.relogin__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--s-3) var(--s-5);
  border: 1px solid var(--border);
  border-bottom: 0;
  border-radius: var(--r-lg) var(--r-lg) 0 0;
  background: var(--surface-2);
}

.relogin__box :deep(.login) {
  border-top-left-radius: 0;
  border-top-right-radius: 0;
}
</style>
