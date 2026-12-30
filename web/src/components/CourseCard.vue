<script setup lang="ts">
/**
 * 课程卡片（精简清爽版）。
 *
 * 列表页只保留一眼要看的信息（平台、紧急状态、课名、进度条、下个 DDL）与三个
 * 直观入口：进入「单课工作台」（预览任务点/测验试答/刷次数）、「单课刷新」与「隐藏」。
 * 写操作不再挤在卡片右边黑盒盲点，全部收进单课工作台，或通过列表顶部的批量模式入队。
 */
import { computed, ref } from 'vue'
import { RouterLink } from 'vue-router'

import type { CourseView, TaskView } from '@/api/types'
import { TASK_STATE_LABEL, useTasksStore } from '@/stores/tasks'
import { countdownText, formatAgo, formatDue, percentText } from '@/utils/format'

import AssignmentItem from './AssignmentItem.vue'
import PlatformChip from './PlatformChip.vue'
import ProgressBar from './ProgressBar.vue'

const props = withDefaults(
  defineProps<{
    course: CourseView
    busy?: boolean
    refreshing?: boolean
    selectable?: boolean
    selected?: boolean
  }>(),
  { busy: false, refreshing: false, selectable: false, selected: false },
)

defineEmits<{
  hide: [course: CourseView]
  refresh: [course: CourseView]
  toggleSelect: [course: CourseView]
}>()

const tasks = useTasksStore()
const expanded = ref(false)
const chaptersOpen = ref(false)

const workbenchRoute = computed(() => ({
  path: `/courses/${encodeURIComponent(props.course.platform)}/${encodeURIComponent(props.course.id)}`,
  query: props.course.key ? { key: props.course.key } : undefined,
}))

const latestTask = computed<TaskView | null>(() => tasks.latestTaskForCourse(props.course.id))
const activeTask = computed<TaskView | null>(() => {
  const t = latestTask.value
  return t && !tasks.isFinished(t) ? t : null
})

const lastOutcome = computed<{ tone: 'ok' | 'danger' | 'muted'; text: string } | null>(() => {
  const t = latestTask.value
  if (!t || !tasks.isFinished(t)) return null
  if (t.state === 'failed') {
    return { tone: 'danger', text: `${tasks.label(t.kind)}失败：${t.error?.message || t.message || '未知原因'}` }
  }
  if (t.state === 'cancelled') {
    return { tone: 'muted', text: `${tasks.label(t.kind)}已取消` }
  }
  const summary = tasks.describeResult(t)
  const tone = tasks.completionTone(t)
  return {
    tone: tone === 'warn' ? 'danger' : tone === 'info' ? 'muted' : 'ok',
    text: summary ? `${tasks.label(t.kind)}：${summary}` : `${tasks.label(t.kind)}完成`,
  }
})

const hasData = computed(() => props.course.has_data !== false)
const percent = computed(() => percentText(props.course.ratio, 1, ''))

const flagTone = computed(() => {
  if (!hasData.value) return 'none'
  if (props.course.overdue > 0) return 'overdue'
  if (props.course.flag === 'done') return 'done'
  if (props.course.pending > 0) return 'pending'
  return 'normal'
})

const next = computed(() => countdownText(props.course.next_due, null))
const pendingAssignments = computed(() => props.course.assignments.filter((a) => a.state !== 'done'))
const hasParts = computed(() => props.course.progress_parts.length > 0)
const chapters = computed(() => props.course.chapters ?? [])
const chapterPending = computed(() =>
  chapters.value.reduce((sum, chapter) => sum + (Number(chapter.pending) || 0), 0),
)
const complete = computed(() => hasData.value && (props.course.ratio ?? 0) >= 1)
const showSummaryBar = computed(() => hasData.value && props.course.progress_parts.length !== 1)
const pendingPoints = computed(() => Number(props.course.pending_points) || 0)

const emptyPartHint = computed(() => {
  if (hasData.value) return '这门课没有细分进度数据，只有总进度。'
  if (pendingPoints.value > 0) {
    return `这门课只公布了「还有 ${pendingPoints.value} 个任务点待完成」，没给总数，所以算不出百分比。`
  }
  return '适配器没有取到这门课的进度或作业数据。'
})
</script>

<template>
  <article
    class="course card"
    :class="[`course--${flagTone}`, { 'course--selected': selected }]"
  >
    <header class="course__head">
      <div class="course__id">
        <div class="course__chips">
          <label v-if="selectable" class="course__check" @click.stop>
            <input
              type="checkbox"
              :checked="selected"
              :aria-label="`选择 ${course.name}`"
              @change="$emit('toggleSelect', course)"
            />
          </label>
          <PlatformChip :platform="course.platform" :name="course.platform_name" color="" />
          <span v-if="course.overdue" class="pill pill--danger">逾期 {{ course.overdue }}</span>
          <span v-else-if="course.pending" class="pill pill--warn">待办 {{ course.pending }}</span>
          <span v-else-if="complete" class="pill pill--ok">已全部完成</span>
          <span v-else-if="hasData" class="pill pill--neutral">进行中</span>
          <span v-else-if="pendingPoints" class="pill pill--warn">剩 {{ pendingPoints }} 任务点</span>
          <span v-else class="pill pill--neutral">无进度数据</span>
        </div>

        <h3 class="course__name truncate" :title="course.name">
          <RouterLink class="course__titlelink" :to="workbenchRoute">{{ course.name }}</RouterLink>
        </h3>

        <p class="course__meta">
          <span v-if="course.teacher">{{ course.teacher }}</span>
          <span v-if="course.term" class="faint">{{ course.term }}</span>
          <a v-if="course.url" class="course__link" :href="course.url" target="_blank" rel="noreferrer noopener">
            原页面 ↗
          </a>
          <button
            type="button"
            class="course__textbtn"
            :disabled="refreshing"
            title="只刷新这一门课的最新进度和作业（1~2 秒）"
            @click="$emit('refresh', course)"
          >
            {{ refreshing ? '刷新中…' : '刷新本课' }}
          </button>
          <button
            type="button"
            class="course__textbtn course__textbtn--warn"
            :disabled="busy"
            :title="`隐藏「${course.name}」：作业不再出现在待办和总览里`"
            @click="$emit('hide', course)"
          >
            {{ busy ? '隐藏中…' : '隐藏' }}
          </button>
        </p>
      </div>

      <div class="course__side">
        <p class="course__pct" :class="{ 'course__pct--missing': !hasData }">
          <span v-if="hasData" class="course__num">{{ percent }}</span>
          <span v-else class="course__nodata">无数据</span>
        </p>
        <RouterLink class="btn btn--sm course__enter" :class="course.platform === 'chaoxing' ? 'btn--primary' : ''" :to="workbenchRoute">
          {{ course.platform === 'chaoxing' ? '工作台 →' : '详情 →' }}
        </RouterLink>
      </div>
    </header>

    <!-- 实时任务进度 / 最近一次执行结果 -->
    <div v-if="activeTask" class="course__taskbar">
      <div class="row">
        <span class="pill" :class="activeTask.state === 'queued' ? 'pill--warn' : 'pill--accent'">
          {{ activeTask.cancel_requested ? '取消中…' : (TASK_STATE_LABEL[activeTask.state] ?? activeTask.state) }}
        </span>
        <span class="course__taskmsg truncate" :title="activeTask.message">
          {{ tasks.label(activeTask.kind) }} · {{ activeTask.message || '准备中…' }}
        </span>
        <button
          type="button"
          class="btn btn--ghost btn--sm"
          :disabled="activeTask.cancel_requested"
          @click="tasks.cancel(activeTask.id)"
        >
          {{ activeTask.state === 'queued' ? '移出队列' : '取消' }}
        </button>
        <button type="button" class="btn btn--ghost btn--sm" @click="tasks.openPanel()">日志</button>
      </div>
      <ProgressBar v-if="activeTask.state !== 'queued'" :ratio="activeTask.progress" size="sm" show-value />
    </div>
    <p v-else-if="lastOutcome" class="course__outcome" :class="`course__outcome--${lastOutcome.tone}`">
      {{ lastOutcome.text }}
    </p>

    <div v-if="showSummaryBar" class="course__bar">
      <ProgressBar :ratio="course.ratio" label="总进度" size="sm" show-value />
    </div>

    <div v-if="hasParts" class="course__parts">
      <ProgressBar
        v-for="part in course.progress_parts"
        :key="part.label"
        :ratio="part.ratio"
        :label="`${part.label} ${part.done}/${part.total}`"
        size="sm"
        show-value
      />
    </div>
    <p v-else class="course__noparts faint">{{ emptyPartHint }}</p>

    <div v-if="chapters.length" class="course__chapters">
      <button
        type="button"
        class="course__toggle"
        :aria-expanded="chaptersOpen"
        @click="chaptersOpen = !chaptersOpen"
      >
        <span class="course__caret" aria-hidden="true">{{ chaptersOpen ? '▾' : '▸' }}</span>
        还差任务点的章节
        <span class="pill pill--neutral">{{ chapters.length }} 节</span>
        <span class="faint">共 {{ chapterPending }} 个任务点</span>
      </button>

      <ul v-if="chaptersOpen" class="course__chapter-list">
        <li
          v-for="(chapter, index) in chapters"
          :key="`${chapter.sbar}-${chapter.name}-${index}`"
          class="course__chapter"
          :style="{ paddingLeft: `${0.6 + (Number(chapter.depth) || 0) * 0.9}rem` }"
        >
          <span v-if="chapter.sbar" class="course__chapter-sbar">{{ chapter.sbar }}</span>
          <span class="course__chapter-name">{{ chapter.name }}</span>
          <span v-if="chapter.unit" class="course__chapter-unit faint">{{ chapter.unit }}</span>
          <span class="pill pill--warn">还差 {{ chapter.pending }}</span>
        </li>
      </ul>
    </div>

    <p class="course__footer">
      <span>最近活跃：{{ formatAgo(course.last_active, new Date(), '暂无记录') }}</span>
      <span aria-hidden="true">·</span>
      <span v-if="course.next_due">
        下一项截止：{{ formatDue(course.next_due) }}<span v-if="course.next_due_title">（{{ course.next_due_title }}）</span>
        <span class="course__count" :class="`course__count--${next.tone}`">{{ next.text }}</span>
      </span>
      <span v-else>下一项截止：无</span>
      <span aria-hidden="true">·</span>
      <span>已完成 {{ course.done }} 项</span>
    </p>

    <div v-if="course.assignments.length" class="course__hw">
      <button
        type="button"
        class="course__toggle"
        :aria-expanded="expanded"
        @click="expanded = !expanded"
      >
        <span class="course__caret" aria-hidden="true">{{ expanded ? '▾' : '▸' }}</span>
        作业明细
        <span class="pill pill--neutral">{{ course.assignments.length }} 项</span>
        <span v-if="pendingAssignments.length" class="faint">其中 {{ pendingAssignments.length }} 项未完成</span>
      </button>

      <ul v-if="expanded" class="course__list">
        <AssignmentItem v-for="item in course.assignments" :key="item.uid" :item="item" :show-course="false" />
      </ul>
    </div>
  </article>
</template>

<style scoped>
.course {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
  padding: var(--s-5);
  overflow: hidden;
  transition: border-color var(--dur-fast) var(--ease);
}

.course--selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent-border);
}

.course::before {
  content: '';
  position: absolute;
  inset: 0 auto 0 0;
  width: 3px;
  background: var(--border-strong);
}

.course--overdue::before {
  background: var(--danger);
}
.course--pending::before {
  background: var(--warn);
}
.course--done::before {
  background: var(--ok);
}

.course__head {
  display: flex;
  gap: var(--s-4);
  align-items: flex-start;
  justify-content: space-between;
}

.course__id {
  min-width: 0;
  flex: 1 1 auto;
}

.course__chips {
  display: flex;
  gap: var(--s-2);
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: var(--s-2);
}

.course__check {
  display: inline-flex;
  align-items: center;
  cursor: pointer;
}

.course__name {
  font-size: var(--fs-lg);
}

.course__titlelink {
  color: inherit;
}

.course__titlelink:hover {
  color: var(--accent);
}

.course__meta {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  flex-wrap: wrap;
  margin-top: 0.25rem;
  color: var(--text-muted);
  font-size: var(--fs-sm);
}

.course__link {
  font-size: var(--fs-sm);
}

.course__textbtn {
  padding: 0;
  border: 0;
  background: none;
  color: var(--text-faint);
  font: inherit;
  font-size: var(--fs-sm);
  cursor: pointer;
  text-decoration: underline dotted;
  text-underline-offset: 3px;
}

.course__textbtn:hover:not(:disabled) {
  color: var(--accent);
}

.course__textbtn--warn:hover:not(:disabled) {
  color: var(--warn);
}

.course__textbtn:disabled {
  cursor: progress;
  opacity: 0.6;
}

.course__side {
  display: flex;
  flex: none;
  flex-direction: column;
  gap: var(--s-2);
  align-items: flex-end;
}

.course__enter {
  white-space: nowrap;
}

.course__pct {
  flex: none;
  text-align: right;
}

.course__num {
  font-size: var(--fs-2xl);
  font-weight: 680;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}

.course__nodata {
  color: var(--text-faint);
  font-size: var(--fs-lg);
  font-weight: 600;
}

.course__taskbar {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--accent-border);
  border-radius: var(--r-sm);
  background: var(--accent-soft);
}

.course__taskmsg {
  flex: 1 1 auto;
  min-width: 0;
  font-size: var(--fs-xs);
  color: var(--text-muted);
}

.course__outcome {
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.course__outcome--ok {
  color: var(--ok);
}

.course__outcome--danger {
  color: var(--danger);
}

.course__outcome--muted {
  color: var(--text-faint);
}

.course__parts {
  display: grid;
  gap: var(--s-3);
}

@media (min-width: 900px) {
  .course__parts {
    grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr));
  }
}

.course__noparts {
  padding: var(--s-2) 0;
  font-size: var(--fs-sm);
}

.course__chapters {
  margin-top: calc(-1 * var(--s-1));
}

.course__chapter-list {
  margin: 0 0 var(--s-1);
  padding: 0;
  max-height: 16rem;
  overflow-y: auto;
  list-style: none;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  background: var(--surface-2);
}

.course__chapter {
  display: flex;
  gap: var(--s-2);
  align-items: baseline;
  padding: 0.35rem 0.6rem;
  font-size: var(--fs-sm);
}

.course__chapter + .course__chapter {
  border-top: 1px solid var(--border-subtle);
}

.course__chapter-sbar {
  flex: none;
  min-width: 3.2rem;
  color: var(--text-faint);
  font-variant-numeric: tabular-nums;
}

.course__chapter-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.course__chapter-unit {
  flex: none;
  font-size: var(--fs-xs);
}

.course__chapter .pill {
  flex: none;
  margin-left: auto;
}

.course__footer {
  display: flex;
  gap: var(--s-2);
  align-items: center;
  flex-wrap: wrap;
  padding-top: var(--s-1);
  border-top: 1px solid var(--border-subtle);
  color: var(--text-faint);
  font-size: var(--fs-sm);
}

.course__count {
  margin-left: var(--s-2);
  font-weight: 600;
}

.course__count--overdue {
  color: var(--danger);
}
.course__count--urgent {
  color: var(--warn);
}

.course__hw {
  margin-top: var(--s-1);
}

.course__toggle {
  display: flex;
  gap: var(--s-2);
  align-items: center;
  width: 100%;
  padding: var(--s-2) 0;
  border: 0;
  background: none;
  color: var(--text-muted);
  font: inherit;
  font-size: var(--fs-sm);
  text-align: left;
  cursor: pointer;
}

.course__toggle:hover {
  color: var(--text);
}

.course__caret {
  width: 0.7rem;
  color: var(--text-faint);
}

.course__list {
  margin: var(--s-1) 0 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  overflow: hidden;
  background: var(--surface-2);
}

.course__list > :deep(li + li) {
  border-top: 1px solid var(--border-subtle);
}
</style>
