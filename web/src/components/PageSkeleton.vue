<script setup lang="ts">
/**
 * 加载中的占位骨架。
 *
 * 为什么要有它：以前数据没回来时页面上什么都没有，回来的一瞬间整屏内容「啪」
 * 一下冒出来 —— 那一下就是很多人说的「生硬」。占位块先把版面撑住，数据到位后
 * 原地替换，视觉上是连续变化的。
 *
 * 只描述版式，不描述数据：块的数量按常见情形给默认值，宁可多一块也不要先空着。
 */
withDefaults(
  defineProps<{
    /** 顶部指标卡的数量，0 表示这一页没有指标区。 */
    kpis?: number
    /** 下面列出的卡片条数。 */
    rows?: number
    /** 用网格排布（课程页那种一排三张）。 */
    grid?: boolean
    /** 读屏器念的一句话。 */
    label?: string
  }>(),
  { kpis: 4, rows: 3, grid: false, label: '正在加载' },
)
</script>

<template>
  <div class="skel" role="status" aria-live="polite">
    <span class="sr-only">{{ label }}…</span>

    <div v-if="kpis" class="skel__kpis">
      <div v-for="i in kpis" :key="`k${i}`" class="skeleton skeleton--block skel__kpi" />
    </div>

    <div :class="grid ? 'skel__grid' : 'skel__rows'">
      <div v-for="i in rows" :key="`r${i}`" class="skel__card">
        <div class="skeleton skeleton--title skel__w40" />
        <div class="skeleton skeleton--text skel__w85" />
        <div class="skeleton skeleton--text skel__w60" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.skel {
  display: flex;
  flex-direction: column;
  gap: var(--s-4);
}

.skel__kpis {
  display: grid;
  gap: var(--s-3);
  grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr));
}

.skel__kpi {
  height: 5.25rem;
}

.skel__rows {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
}

.skel__grid {
  display: grid;
  gap: var(--s-4);
  grid-template-columns: repeat(auto-fill, minmax(19rem, 1fr));
}

.skel__card {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
  padding: var(--s-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-md);
  background: var(--surface);
}

.skel__w40 {
  width: 40%;
}

.skel__w85 {
  width: 85%;
}

.skel__w60 {
  width: 60%;
}
</style>
