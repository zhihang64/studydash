<script setup lang="ts">
/**
 * 单课工作台：把一门课的「任务点预览与勾选补齐」「章节测验试答预览与交卷」
 * 「作业明细」「刷学习次数与历史记录」收进一个清爽的三标签页工作区，
 * 告别课程卡右边挤成一团的黑盒按钮。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { api } from '@/api/client'
import type {
  QuizPreviewItem,
  QuizPreviewReply,
  TargetPreviewItem,
  TargetPreviewReply,
} from '@/api/types'
import AssignmentItem from '@/components/AssignmentItem.vue'
import EmptyState from '@/components/EmptyState.vue'
import NoteBanner from '@/components/NoteBanner.vue'
import PageSkeleton from '@/components/PageSkeleton.vue'
import PlatformChip from '@/components/PlatformChip.vue'
import ProgressBar from '@/components/ProgressBar.vue'
import { toast } from '@/composables/useToast'
import { useCatalogStore } from '@/stores/catalog'
import { useDashboardStore } from '@/stores/dashboard'
import { TASK_STATE_LABEL, useTasksStore } from '@/stores/tasks'
import { formatDateTime, formatDuration, percentText } from '@/utils/format'

type TabKey = 'targets' | 'quizzes' | 'history'

const route = useRoute()
const router = useRouter()
const dash = useDashboardStore()
const catalog = useCatalogStore()
const tasks = useTasksStore()

const platform = computed(() => String(route.params.platform || ''))
const courseId = computed(() => String(route.params.id || ''))
const courseKeyParam = computed(() => (typeof route.query.key === 'string' ? route.query.key : ''))

const course = computed(() => dash.courseById(platform.value, courseId.value, courseKeyParam.value))
const isChaoxing = computed(() => platform.value === 'chaoxing')

const activeTab = ref<TabKey>(isChaoxing.value ? 'targets' : 'quizzes')

watch(isChaoxing, (cx) => {
  if (!cx && activeTab.value === 'targets') activeTab.value = 'quizzes'
})

/* ----------------------------------------------------------- 课程实时任务 */

const courseTasks = computed(() => tasks.tasksForCourse(courseId.value))
const runningTask = computed(
  () => courseTasks.value.find((r) => !tasks.isFinished(r.task))?.task ?? null,
)

/* ----------------------------------------------------------- Tab 1: 任务点 */

const targetsLoading = ref(false)
const loadingMoreTargets = ref(false)
const targetsError = ref('')
const targetsData = ref<TargetPreviewReply | null>(null)
const kindFilter = ref('all')
const selectedJobIds = ref<string[]>([])
const wbMode = ref<'browser' | 'paced' | 'smart' | 'ramp'>('browser')
const wbSpeed = ref(1)
const wbWorkers = ref(1)
const wbHeadless = ref(true)
const wbAutoUnlock = ref(true)

const filteredTargets = computed<TargetPreviewItem[]>(() => {
  const items = targetsData.value?.items ?? []
  if (kindFilter.value === 'all') return items
  if (kindFilter.value === 'media') return items.filter((i) => i.kind === 'video' || i.kind === 'audio')
  if (kindFilter.value === 'text') return items.filter((i) => i.kind === 'read' || i.kind === 'document')
  return items.filter((i) => i.kind === kindFilter.value)
})

const groupedTargets = computed(() => {
  const map = new Map<string, TargetPreviewItem[]>()
  for (const item of filteredTargets.value) {
    const ch = item.chapter || '未分组章节'
    const list = map.get(ch)
    if (list) list.push(item)
    else map.set(ch, [item])
  }
  return Array.from(map.entries()).map(([chapter, items]) => ({ chapter, items }))
})

function isItemSelectable(item: TargetPreviewItem): boolean {
  if (item.selectable) return true
  // 未开启课程级 chapterCapture 时，已有播放记录的视频也会带 videoFaceCaptureEnc；
  // 真实浏览器模式可直接从断点续播补完，不必锁死成不可选。
  if (
    wbMode.value === 'browser' &&
    !targetsData.value?.course_capture?.enabled &&
    item.status === 'face_capture' &&
    (item.duration <= 0 || item.play_time_s < item.duration)
  ) {
    return true
  }
  return false
}

const selectableTargets = computed(() => filteredTargets.value.filter(isItemSelectable))

async function loadTargets(force = false): Promise<void> {
  if (!isChaoxing.value || !courseId.value) return
  targetsLoading.value = true
  targetsError.value = ''
  try {
    const res = await api.previewTargets({
      platform: 'chaoxing',
      course_id: courseId.value,
      force,
      max_chapters: 25,
      chapter_offset: 0,
    })
    targetsData.value = res
    selectedJobIds.value = res.items.filter(isItemSelectable).map((i) => i.jobid)
  } catch (err) {
    targetsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    targetsLoading.value = false
  }
}

async function loadMoreTargets(): Promise<void> {
  if (!isChaoxing.value || !courseId.value || !targetsData.value?.has_more || loadingMoreTargets.value) return
  loadingMoreTargets.value = true
  targetsError.value = ''
  try {
    const prevSelected = new Set(selectedJobIds.value)
    const prevIds = new Set(targetsData.value.items.map((i) => i.jobid))
    const res = await api.previewTargets({
      platform: 'chaoxing',
      course_id: courseId.value,
      max_chapters: 25,
      chapter_offset: targetsData.value.scanned_chapters ?? 25,
    })
    targetsData.value = res
    // 保留用户原有勾选状态，并自动勾选本批新扫出的可上报项
    res.items.forEach((item) => {
      if (!prevIds.has(item.jobid) && isItemSelectable(item)) prevSelected.add(item.jobid)
    })
    selectedJobIds.value = Array.from(prevSelected)
  } catch (err) {
    targetsError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingMoreTargets.value = false
  }
}

async function enqueueWholeCourse(): Promise<void> {
  const created = await tasks.start('writeback', {
    platform: 'chaoxing',
    course_id: courseId.value,
    course_name: course.value?.name || '',
    apply: true,
    mode: wbMode.value,
    speed: wbSpeed.value,
    workers: wbWorkers.value,
    headless: wbHeadless.value,
    auto_unlock: wbAutoUnlock.value,
  })
  if (created) {
    tasks.openPanel()
    toast.ok(
      created.state === 'queued' ? '整门课已加入上报队列' : '整门课已开始后台上报',
      `${course.value?.name || courseId.value}（无需等待前台全量扫描）`,
    )
  }
}

function toggleJob(jobid: string): void {
  if (selectedJobIds.value.includes(jobid)) {
    selectedJobIds.value = selectedJobIds.value.filter((id) => id !== jobid)
  } else {
    selectedJobIds.value = [...selectedJobIds.value, jobid]
  }
}

function selectAllPending(): void {
  selectedJobIds.value = selectableTargets.value.map((i) => i.jobid)
}

function clearSelection(): void {
  selectedJobIds.value = []
}

async function runSelectedWriteback(): Promise<void> {
  const pickedItems = filteredTargets.value.filter(
    (i) => isItemSelectable(i) && selectedJobIds.value.includes(i.jobid),
  )
  const ids = pickedItems.map((i) => i.jobid)
  const knowledgeIds = Array.from(new Set(pickedItems.map((i) => i.knowledge_id).filter(Boolean)))
  if (!ids.length) {
    toast.warn('还没有勾选可上报的任务点', '先勾选至少一个「可上报」项再执行。')
    return
  }
  const allSelected =
    !targetsData.value?.has_more &&
    ids.length === selectableTargets.value.length &&
    kindFilter.value === 'all'
  const created = await tasks.start('writeback', {
    platform: 'chaoxing',
    course_id: courseId.value,
    course_name: course.value?.name || '',
    apply: true,
    // 精确勾选时同时传 knowledge_ids，后端只扫对应章节秒启动；全选且开启闯关解锁时自动重扫下一章
    ...(allSelected && wbAutoUnlock.value
      ? { auto_unlock: true }
      : { job_ids: ids, knowledge_ids: knowledgeIds }),
    mode: wbMode.value,
    speed: wbSpeed.value,
    workers: wbWorkers.value,
    headless: wbHeadless.value,
  })
  if (created) {
    toast.ok(
      created.state === 'queued' ? '已加入上报队列' : '已开始上报任务点',
      `${course.value?.name || courseId.value}（${ids.length} 个任务点）`,
    )
  }
}

function targetStatusPill(item: TargetPreviewItem): { cls: string; text: string } {
  if (item.status === 'pending') return { cls: 'pill--accent', text: '可上报' }
  if (item.status === 'passed') return { cls: 'pill--ok', text: '已完成' }
  if (item.status === 'face_capture') {
    if (isItemSelectable(item)) {
      return {
        cls: 'pill--accent',
        text: item.play_time_s > 0 ? `续播 (${formatDuration(item.play_time_s)})` : '浏览器可补',
      }
    }
    return { cls: 'pill--warn', text: '人脸抓拍' }
  }
  if (item.status === 'stuck') return { cls: 'pill--danger', text: '平台死态' }
  return { cls: 'pill--neutral', text: '不可上报' }
}

/* ----------------------------------------------------------- Tab 2: 测验与作业 */

const quizLoading = ref(false)
const quizSolving = ref(false)
const quizError = ref('')
const quizData = ref<QuizPreviewReply | null>(null)
const selectedQuizIds = ref<string[]>([])
const expandedQuizIds = ref<string[]>([])
const assignmentFilter = ref<'all' | 'pending'>('all')

const visibleAssignments = computed(() => {
  const all = course.value?.assignments ?? []
  if (assignmentFilter.value === 'pending') return all.filter((a) => a.state !== 'done')
  return all
})

async function scanQuizzes(solve = false): Promise<void> {
  if (!isChaoxing.value || !courseId.value) return
  if (solve) quizSolving.value = true
  else quizLoading.value = true
  quizError.value = ''
  try {
    const res = await api.previewQuizzes({
      platform: 'chaoxing',
      course_id: courseId.value,
      solve,
      job_ids: solve && selectedQuizIds.value.length ? selectedQuizIds.value : undefined,
    })
    quizData.value = res
    if (!solve) {
      selectedQuizIds.value = res.quizzes.map((q) => q.jobid)
    } else {
      expandedQuizIds.value = res.quizzes.map((q) => q.jobid)
      toast.ok('试答预览完成（未交卷）', '检查下方每道题的答案与置信度，满意再点提交。')
    }
  } catch (err) {
    quizError.value = err instanceof Error ? err.message : String(err)
  } finally {
    quizLoading.value = false
    quizSolving.value = false
  }
}

function toggleQuizSelect(jobid: string): void {
  if (selectedQuizIds.value.includes(jobid)) {
    selectedQuizIds.value = selectedQuizIds.value.filter((id) => id !== jobid)
  } else {
    selectedQuizIds.value = [...selectedQuizIds.value, jobid]
  }
}

function toggleQuizExpand(jobid: string): void {
  if (expandedQuizIds.value.includes(jobid)) {
    expandedQuizIds.value = expandedQuizIds.value.filter((id) => id !== jobid)
  } else {
    expandedQuizIds.value = [...expandedQuizIds.value, jobid]
  }
}

async function submitSelectedQuizzes(): Promise<void> {
  if (!selectedQuizIds.value.length) {
    toast.warn('没有选中的测验', '请至少勾选一份待做测验。')
    return
  }
  const pickedQuizzes = (quizData.value?.quizzes ?? []).filter((q) =>
    selectedQuizIds.value.includes(q.jobid),
  )
  const knowledgeIds = Array.from(new Set(pickedQuizzes.map((q) => q.knowledge_id).filter(Boolean)))
  const created = await tasks.start('quiz', {
    platform: 'chaoxing',
    course_id: courseId.value,
    course_name: course.value?.name || '',
    apply: true,
    job_ids: [...selectedQuizIds.value],
    ...(knowledgeIds.length ? { knowledge_ids: knowledgeIds } : {}),
  })
  if (created) {
    toast.ok(
      created.state === 'queued' ? '已加入答题队列' : '已开始提交测验',
      `${course.value?.name || courseId.value}（${selectedQuizIds.value.length} 份）`,
    )
  }
}

function quizStatusMeta(q: QuizPreviewItem): { cls: string; text: string } {
  if (q.status === 'ready') return { cls: 'pill--ok', text: `覆盖 ${Math.round(q.coverage * 100)}% · 可交卷` }
  if (q.status === 'low_coverage') return { cls: 'pill--warn', text: `覆盖 ${Math.round(q.coverage * 100)}% · 仅存草稿` }
  if (q.status === 'skipped') return { cls: 'pill--neutral', text: '已跳过' }
  if (q.status === 'failed') return { cls: 'pill--danger', text: '解析失败' }
  return { cls: 'pill--accent', text: '待试答' }
}

/* ----------------------------------------------------------- Tab 3: 刷次数 & 历史 */

const learnLimit = ref(5)
const learnTimes = ref(1)

async function startLearning(): Promise<void> {
  const created = await tasks.start('learning', {
    platform: 'chaoxing',
    course_id: courseId.value,
    course_name: course.value?.name || '',
    apply: true,
    limit: Math.max(1, Number(learnLimit.value) || 5),
    times: Math.max(1, Number(learnTimes.value) || 1),
  })
  if (created) {
    toast.ok(
      created.state === 'queued' ? '已加入刷次数队列' : '已开始刷学习次数',
      `${course.value?.name || courseId.value}（最多 ${learnLimit.value} 节 × ${learnTimes.value} 轮）`,
    )
  }
}

/* ----------------------------------------------------------- 通用操作 */

const refreshing = computed(
  () => dash.refreshingCourse === (course.value?.key || `${platform.value}:${courseId.value}`),
)

async function refreshThisCourse(): Promise<void> {
  if (!course.value) return
  try {
    await dash.refreshCourse(course.value)
    toast.ok(`已刷新「${course.value.name}」`, '进度与作业已局部更新，无需全量重抓。')
    if (isChaoxing.value && activeTab.value === 'targets') {
      void loadTargets(true)
    }
  } catch (err) {
    toast.error('刷新课程失败', err instanceof Error ? err.message : String(err))
  }
}

async function hideThisCourse(): Promise<void> {
  if (!course.value) return
  try {
    await dash.hideCourse(course.value.key)
    toast.ok(`已隐藏「${course.value.name}」`, '可在「已隐藏课程」里随时恢复。')
    void router.push('/courses')
  } catch (err) {
    toast.error('隐藏失败', err instanceof Error ? err.message : String(err))
  }
}

// 当前课程任务跑完后，若处于任务点页自动刷新清单
watch(
  () => tasks.lastFinishedId,
  (id) => {
    const rec = id ? tasks.find(id) : undefined
    if (
      rec &&
      rec.task.meta?.course_id === courseId.value &&
      rec.task.state === 'done' &&
      rec.task.kind === 'writeback' &&
      rec.task.result?.applied
    ) {
      void loadTargets(true)
    }
  },
)

onMounted(async () => {
  await Promise.all([dash.load(), catalog.load()])
  if (isChaoxing.value) {
    void loadTargets(false)
  }
})
</script>

<template>
  <div class="stack">
    <!-- 顶栏面包屑 -->
    <header class="wb-head">
      <div class="wb-head__left">
        <p class="wb-crumb faint">
          <RouterLink to="/courses">← 返回全部课程</RouterLink>
        </p>
        <div class="wb-head__title">
          <PlatformChip v-if="course" :platform="course.platform" :name="course.platform_name" />
          <h1>{{ course?.name || '课程工作台' }}</h1>
          <span v-if="course?.has_data" class="wb-pct mono">{{ percentText(course.ratio) }}</span>
        </div>
        <p v-if="course" class="muted wb-sub">
          <span v-if="course.teacher">{{ course.teacher }}</span>
          <span v-if="course.term">· {{ course.term }}</span>
          <span v-if="course.pending">· {{ course.pending }} 项待办</span>
          <span v-if="course.overdue" class="wb-bad">· {{ course.overdue }} 项逾期</span>
        </p>
      </div>

      <div v-if="course" class="row">
        <button
          type="button"
          class="btn btn--sm"
          :disabled="refreshing"
          @click="refreshThisCourse"
        >
          {{ refreshing ? '刷新中…' : '刷新本课' }}
        </button>
        <a
          v-if="course.url"
          class="btn btn--ghost btn--sm"
          :href="course.url"
          target="_blank"
          rel="noreferrer noopener"
        >
          打开原页面 ↗
        </a>
        <button type="button" class="btn btn--ghost btn--sm" @click="hideThisCourse">隐藏</button>
      </div>
    </header>

    <PageSkeleton v-if="dash.loading && !course" :kpis="0" :rows="4" label="正在载入课程信息" />

    <EmptyState
      v-else-if="!course"
      icon="▤"
      title="找不到这门课"
      body="它可能已被隐藏，或者最近一次同步没有拉到。"
    >
      <RouterLink class="btn btn--primary" to="/courses">返回课程列表</RouterLink>
    </EmptyState>

    <template v-else>
      <!-- 进度概览条 -->
      <section v-if="course.has_data || course.progress_parts.length" class="card wb-overview">
        <div v-if="course.progress_parts.length" class="wb-parts">
          <ProgressBar
            v-for="part in course.progress_parts"
            :key="part.label"
            :ratio="part.ratio"
            :label="`${part.label} ${part.done}/${part.total}`"
            size="sm"
            show-value
          />
        </div>
        <ProgressBar v-else :ratio="course.ratio" label="总进度" size="sm" show-value />
      </section>

      <!-- 实时任务进度条 -->
      <section v-if="runningTask" class="card wb-live">
        <div class="row">
          <span class="pill" :class="runningTask.state === 'queued' ? 'pill--warn' : 'pill--accent'">
            {{ runningTask.state === 'queued' ? '排队中' : '执行中' }}
          </span>
          <strong>{{ tasks.displayTitle(runningTask) }}</strong>
          <span class="muted">{{ runningTask.cancel_requested ? '正在取消…' : runningTask.message }}</span>
          <span class="spacer" />
          <button
            type="button"
            class="btn btn--ghost btn--sm"
            :disabled="runningTask.cancel_requested"
            @click="tasks.cancel(runningTask.id)"
          >
            {{ runningTask.cancel_requested ? '取消中…' : '取消' }}
          </button>
          <button type="button" class="btn btn--sm" @click="tasks.openPanel()">实时日志</button>
        </div>
        <ProgressBar
          v-if="runningTask.state !== 'queued'"
          :ratio="runningTask.progress"
          size="sm"
          show-value
        />
      </section>

      <!-- 三标签切换栏 -->
      <nav class="wb-tabs" role="tablist" aria-label="单课工作台功能区">
        <button
          v-if="isChaoxing"
          type="button"
          role="tab"
          class="wb-tab"
          :class="{ 'wb-tab--on': activeTab === 'targets' }"
          :aria-selected="activeTab === 'targets'"
          @click="activeTab = 'targets'"
        >
          任务点清单
          <span v-if="targetsData" class="wb-tab__badge">{{ targetsData.counts.pending }}</span>
        </button>
        <button
          type="button"
          role="tab"
          class="wb-tab"
          :class="{ 'wb-tab--on': activeTab === 'quizzes' }"
          :aria-selected="activeTab === 'quizzes'"
          @click="activeTab = 'quizzes'"
        >
          {{ isChaoxing ? '章节测验与作业' : '作业明细' }}
          <span v-if="course.assignments.length" class="wb-tab__badge">{{ course.assignments.length }}</span>
        </button>
        <button
          type="button"
          role="tab"
          class="wb-tab"
          :class="{ 'wb-tab--on': activeTab === 'history' }"
          :aria-selected="activeTab === 'history'"
          @click="activeTab = 'history'"
        >
          {{ isChaoxing ? '刷学习次数与记录' : '执行记录' }}
          <span v-if="courseTasks.length" class="wb-tab__badge">{{ courseTasks.length }}</span>
        </button>
      </nav>

      <!-- ==================== TAB 1：任务点预览与勾选补齐 ==================== -->
      <section v-if="activeTab === 'targets' && isChaoxing" class="card stack">
        <header class="card__head">
          <div>
            <h2 class="card__title">
              任务点清单
              <span v-if="targetsData?.cached" class="pill pill--neutral">本地缓存</span>
            </h2>
            <p class="card__hint">
              先看清每个节点的真实状态（可补 / 人脸抓拍 / 平台死态），只勾选想补的项加入后台队列。
            </p>
          </div>
          <div class="row">
            <button
              type="button"
              class="btn btn--sm"
              :disabled="targetsLoading"
              @click="loadTargets(true)"
            >
              {{ targetsLoading ? '扫描中…' : '重新扫描' }}
            </button>
            <button
              type="button"
              class="btn btn--primary btn--sm"
              title="大课（如数百章节）不用等前台扫完，直接把整门课丢进后台队列按策略推进"
              @click="enqueueWholeCourse"
            >
              整门课直接入队
            </button>
          </div>
        </header>

        <NoteBanner v-if="targetsError" tone="danger" title="扫描任务点失败" :body="targetsError">
          <div class="row" style="margin-top: var(--s-2)">
            <button type="button" class="btn btn--sm" :disabled="targetsLoading" @click="loadTargets(true)">
              重试扫描（前 25 章）
            </button>
            <button type="button" class="btn btn--primary btn--sm" @click="enqueueWholeCourse">
              跳过扫描，整门课直接加入后台队列
            </button>
          </div>
        </NoteBanner>

        <PageSkeleton v-if="targetsLoading && !targetsData" :kpis="0" :rows="4" label="正在读取章节与知识卡片" />

        <template v-else-if="targetsData">
          <!-- 汇总指标条 -->
          <div class="row wb-stats">
            <span class="pill pill--accent">可上报 {{ targetsData.counts.pending }}</span>
            <span class="pill pill--ok">已完成 {{ targetsData.counts.passed }}</span>
            <span v-if="targetsData.counts.face_capture" class="pill pill--warn">
              人脸抓拍跳过 {{ targetsData.counts.face_capture }}
            </span>
            <span v-if="targetsData.counts.stuck" class="pill pill--danger">
              平台死态 {{ targetsData.counts.stuck }}
            </span>
            <span v-if="targetsData.counts.unsupported" class="pill pill--neutral">
              测验/讨论等 {{ targetsData.counts.unsupported }}
            </span>
            <span v-if="targetsData.mission" class="faint wb-mission">
              平台计数：{{ targetsData.mission.done }}/{{ targetsData.mission.total }}
            </span>
          </div>

          <!-- 筛选与操作栏 -->
          <div class="wb-actionbar">
            <div class="row">
              <select v-model="kindFilter" class="select wb-select" aria-label="按类型筛选">
                <option value="all">全部类型</option>
                <option value="media">仅音视频</option>
                <option value="text">仅阅读/文档</option>
                <option value="book">仅图书</option>
                <option value="live">仅直播</option>
              </select>
              <button type="button" class="btn btn--ghost btn--sm" @click="selectAllPending">
                全选可补项（{{ selectableTargets.length }}）
              </button>
              <button
                v-if="selectedJobIds.length"
                type="button"
                class="btn btn--ghost btn--sm"
                @click="clearSelection"
              >
                清空勾选
              </button>
            </div>

            <div class="row">
              <label class="wb-inline" title="真实浏览器播放：用本机 Edge/Chrome 静音播放超星官方播放器，最稳过严风控课；纯协议模式仅适用于未开流控的旧课">
                <span class="faint">策略</span>
                <select v-model="wbMode" class="select wb-select">
                  <option value="browser">真实浏览器播放（推荐最稳）</option>
                  <option value="paced">纯协议心跳挂机</option>
                  <option value="smart">协议智能降级（高风险）</option>
                  <option value="ramp">协议递进快刷（高风险）</option>
                </select>
              </label>
              <label
                v-if="wbMode !== 'ramp'"
                class="wb-inline"
                title="播放/挂机速率（1.0x 原速最稳；部分课程禁倍速会自动回落 1.0x）"
              >
                <span class="faint">倍速</span>
                <select v-model.number="wbSpeed" class="select wb-select-xs">
                  <option :value="1">1.0x（最稳）</option>
                  <option :value="1.5">1.5x</option>
                  <option :value="2">2.0x</option>
                </select>
              </label>
              <label class="wb-inline" title="超星服务端对同账号同时播多路视频有 20 秒互斥踢停，真实浏览器模式强烈推荐选 1（单路顺序播放，通过率 100%）">
                <span class="faint">并发</span>
                <select v-model.number="wbWorkers" class="select wb-select-xs">
                  <option :value="1">1（最稳）</option>
                  <option :value="2">2</option>
                  <option :value="4">4</option>
                  <option :value="6">6</option>
                  <option v-if="wbMode !== 'browser'" :value="8">8</option>
                </select>
              </label>
              <label
                v-if="wbMode === 'browser'"
                class="wb-inline"
                title="勾选则在后台静默播放；取消勾选会弹出真实 Edge/Chrome 窗口便于观察或手动过验证"
              >
                <input v-model="wbHeadless" type="checkbox" />
                <span>后台静默</span>
              </label>
              <label class="wb-inline" title="全选任务点时，若课程有闯关章节锁，补完当前章后自动重扫解锁下一章">
                <input v-model="wbAutoUnlock" type="checkbox" />
                <span>闯关自动解锁</span>
              </label>
              <button
                type="button"
                class="btn btn--primary btn--sm"
                :disabled="!selectedJobIds.length"
                @click="runSelectedWriteback"
              >
                加入队列上报（已选 {{ selectedJobIds.length }}）
              </button>
            </div>
          </div>

          <NoteBanner
            v-if="targetsData.course_capture?.enabled"
            tone="warn"
            :title="`该课程已开启课程级人脸抓拍（${targetsData.course_capture.flags.join(' / ')}）`"
            body="未播放过的视频在卡片里暂未打标，但平台开启了开播/播放中人脸识别校验：纯协议上报视频可能只会涨播放进度而返回 isPassed=false（本工具不绕过人脸验证）。建议仅用「真实心跳 1.0x」拿 1 个短视频试探，切勿用递进/智能快刷把视频推成死态；阅读/文档/图书/测验不受视频人脸抓拍影响。"
          />

          <NoteBanner
            v-if="targetsData.has_more"
            tone="info"
            :title="`大课分批扫描：已加载前 ${targetsData.scanned_chapters ?? 0} / ${targetsData.total_chapters ?? 0} 个未完成章节`"
            body="为避免大课等待超时，已优先展示前一批未完成章节；可以分批追加，或直接点右上角「整门课直接入队」放后台自动跑完。"
          >
            <div class="row" style="margin-top: var(--s-2)">
              <button
                type="button"
                class="btn btn--sm"
                :disabled="loadingMoreTargets"
                @click="loadMoreTargets"
              >
                {{ loadingMoreTargets ? '正在扫描下一批…' : '继续扫描后 25 章' }}
              </button>
              <button type="button" class="btn btn--primary btn--sm" @click="enqueueWholeCourse">
                整门课直接加入后台队列
              </button>
            </div>
          </NoteBanner>

          <EmptyState
            v-if="!groupedTargets.length"
            compact
            icon="✓"
            title="这个范围里没有任务点"
            body="可能已经全部完成，或者换一个类型筛选试试。"
          />

          <div v-else class="wb-chapters">
            <div v-for="group in groupedTargets" :key="group.chapter" class="wb-chapter">
              <h3 class="wb-chapter__title">{{ group.chapter }}</h3>
              <ul class="wb-tlist">
                <li
                  v-for="item in group.items"
                  :key="item.jobid"
                  class="wb-titem"
                  :class="{ 'wb-titem--muted': !isItemSelectable(item) }"
                >
                  <input
                    type="checkbox"
                    :disabled="!isItemSelectable(item)"
                    :checked="selectedJobIds.includes(item.jobid)"
                    :aria-label="`选择 ${item.title}`"
                    @change="toggleJob(item.jobid)"
                  />
                  <span class="pill pill--neutral">{{ item.kind_label }}</span>
                  <span class="wb-titem__name truncate" :title="item.title">{{ item.title }}</span>
                  <span v-if="item.duration" class="faint mono wb-titem__dur">
                    {{ formatDuration(item.duration) }}
                  </span>
                  <span class="pill" :class="targetStatusPill(item).cls" :title="item.reason">
                    {{ targetStatusPill(item).text }}
                  </span>
                </li>
              </ul>
            </div>
          </div>
        </template>
      </section>

      <!-- ==================== TAB 2：章节测验试答预览 & 作业 ==================== -->
      <div v-if="activeTab === 'quizzes'" class="stack">
        <section v-if="isChaoxing" class="card stack">
          <header class="card__head">
            <div>
              <h2 class="card__title">章节测验 · 试答预览再交卷</h2>
              <p class="card__hint">
                先让大模型/题库做一轮只读试答（绝不交卷），确认答案和覆盖率满意后再提交。
              </p>
            </div>
            <div class="row">
              <button
                type="button"
                class="btn btn--sm"
                :disabled="quizLoading || quizSolving"
                @click="scanQuizzes(false)"
              >
                {{ quizLoading ? '扫描中…' : '扫描待做测验' }}
              </button>
              <button
                type="button"
                class="btn btn--primary btn--sm"
                :disabled="quizLoading || quizSolving"
                @click="scanQuizzes(true)"
              >
                {{ quizSolving ? 'AI / 题库试答中…' : '试答预览（不交卷）' }}
              </button>
            </div>
          </header>

          <NoteBanner v-if="quizError" tone="danger" title="测验扫描/试答失败" :body="quizError" />

          <template v-if="quizData">
            <div class="row">
              <span class="faint">
                共 {{ quizData.quizzes.length }} 份待做测验
                <template v-if="quizData.solved">
                  · 答题引擎：<strong>{{ quizData.engine || '未配置' }}</strong>
                  · 交卷阈值：{{ Math.round(quizData.cover_rate * 100) }}%
                </template>
              </span>
              <span class="spacer" />
              <button
                v-if="quizData.quizzes.length"
                type="button"
                class="btn btn--primary btn--sm"
                :disabled="!selectedQuizIds.length"
                @click="submitSelectedQuizzes"
              >
                加入队列提交选中的 {{ selectedQuizIds.length }} 份测验
              </button>
            </div>

            <EmptyState
              v-if="!quizData.quizzes.length"
              compact
              icon="✓"
              title="没有待做的章节测验"
              body="已提交或已通过的测验会自动跳过。"
            />

            <div v-else class="stack">
              <article v-for="q in quizData.quizzes" :key="q.jobid" class="wb-quiz">
                <div class="wb-quiz__head">
                  <input
                    type="checkbox"
                    :checked="selectedQuizIds.includes(q.jobid)"
                    @change="toggleQuizSelect(q.jobid)"
                  />
                  <div class="wb-quiz__info">
                    <strong>{{ q.title }}</strong>
                    <span class="faint">{{ q.chapter }}</span>
                  </div>
                  <span class="pill" :class="quizStatusMeta(q).cls">{{ quizStatusMeta(q).text }}</span>
                  <button
                    v-if="q.questions.length"
                    type="button"
                    class="btn btn--ghost btn--sm"
                    @click="toggleQuizExpand(q.jobid)"
                  >
                    {{ expandedQuizIds.includes(q.jobid) ? '收起题目' : `查看 ${q.questions.length} 题` }}
                  </button>
                </div>

                <p v-if="q.reason" class="faint wb-quiz__reason">{{ q.reason }}</p>

                <ol v-if="q.questions.length && expandedQuizIds.includes(q.jobid)" class="wb-qlist">
                  <li v-for="(item, idx) in q.questions" :key="item.id" class="wb-qitem">
                    <div class="wb-qitem__head">
                      <span class="pill pill--neutral">{{ idx + 1 }}. {{ item.type_label }}</span>
                      <span class="wb-qitem__title">{{ item.title }}</span>
                    </div>
                    <div v-if="item.options.length" class="wb-qitem__opts faint">
                      <span v-for="opt in item.options" :key="opt.key">
                        {{ opt.key }}. {{ opt.text }}
                      </span>
                    </div>
                    <div class="wb-qitem__ans">
                      <span class="pill" :class="item.matched ? 'pill--ok' : 'pill--danger'">
                        {{ item.matched ? `拟填：${item.answer}` : '未答出（将留空）' }}
                      </span>
                      <span
                        v-if="item.confidence !== null"
                        class="pill"
                        :class="item.confidence >= 0.75 ? 'pill--ok' : 'pill--warn'"
                      >
                        置信度 {{ Math.round(item.confidence * 100) }}%
                      </span>
                      <span v-if="item.note" class="faint">{{ item.note }}</span>
                    </div>
                  </li>
                </ol>
              </article>
            </div>
          </template>
          <p v-else class="faint">
            点击上方「扫描待做测验」或直接点「试答预览」，可先看清每道题拟填的答案再决定是否提交。
          </p>
        </section>

        <!-- 本课作业列表 -->
        <section class="card stack">
          <header class="card__head">
            <h2 class="card__title">
              本课作业明细
              <span class="card__hint">共 {{ course.assignments.length }} 项</span>
            </h2>
            <div class="row">
              <button
                type="button"
                class="btn btn--sm"
                :class="assignmentFilter === 'all' ? 'btn--primary' : 'btn--ghost'"
                @click="assignmentFilter = 'all'"
              >
                全部
              </button>
              <button
                type="button"
                class="btn btn--sm"
                :class="assignmentFilter === 'pending' ? 'btn--primary' : 'btn--ghost'"
                @click="assignmentFilter = 'pending'"
              >
                仅未完成
              </button>
            </div>
          </header>

          <EmptyState
            v-if="!visibleAssignments.length"
            compact
            icon="✓"
            title="没有作业记录"
            body="这门课目前没有该状态下的作业。"
          />
          <ul v-else class="wb-alist">
            <AssignmentItem
              v-for="item in visibleAssignments"
              :key="item.uid"
              :item="item"
              :show-course="false"
            />
          </ul>
        </section>
      </div>

      <!-- ==================== TAB 3：刷学习次数 & 本课执行记录 ==================== -->
      <div v-if="activeTab === 'history'" class="stack">
        <section v-if="isChaoxing" class="card stack">
          <header class="card__head">
            <div>
              <h2 class="card__title">刷章节学习次数</h2>
              <p class="card__hint">每节需要等待 30 秒服务端心跳窗口，可随时在后台排队或一键取消。</p>
            </div>
          </header>

          <div class="row wb-learn">
            <label class="field">
              <span class="label">刷前几节</span>
              <input v-model.number="learnLimit" class="input wb-num" type="number" min="1" max="50" />
            </label>
            <label class="field">
              <span class="label">每节轮数</span>
              <input v-model.number="learnTimes" class="input wb-num" type="number" min="1" max="20" />
            </label>
            <button type="button" class="btn btn--primary" @click="startLearning">
              加入队列刷学习次数（预计约 {{ Math.ceil((learnLimit * learnTimes * 30) / 60) }} 分钟）
            </button>
          </div>
        </section>

        <section class="card stack">
          <header class="card__head">
            <div>
              <h2 class="card__title">本课执行历史</h2>
              <p class="card__hint">持久化在本机 SQLite 数据库中，重启服务也不会丢失。</p>
            </div>
          </header>

          <EmptyState
            v-if="!courseTasks.length"
            compact
            icon="◷"
            title="还没有执行记录"
            body="对这门课发起的上报、测验答题或刷学习次数都会留在这里。"
          />

          <div v-else class="stack">
            <article v-for="rec in courseTasks" :key="rec.task.id" class="wb-hist">
              <div class="row">
                <strong>{{ tasks.label(rec.task.kind) }}</strong>
                <span
                  class="pill"
                  :class="
                    rec.task.state === 'done'
                      ? 'pill--ok'
                      : rec.task.state === 'failed'
                        ? 'pill--danger'
                        : rec.task.state === 'queued'
                          ? 'pill--warn'
                          : 'pill--neutral'
                  "
                >
                  {{ TASK_STATE_LABEL[rec.task.state] ?? rec.task.state }}
                </span>
                <span class="faint mono">{{ formatDateTime(rec.task.ended_at || rec.task.created_at) }}</span>
              </div>
              <p class="muted wb-hist__msg">
                {{ tasks.describeResult(rec.task) || rec.task.error?.message || rec.task.message }}
              </p>
              <details v-if="rec.logs.length" class="wb-hist__logs">
                <summary class="faint">查看日志（{{ rec.logs.length }} 行）</summary>
                <pre class="mono wb-pre">{{ rec.logs.map((l) => l.text).join('\n') }}</pre>
              </details>
            </article>
          </div>
        </section>
      </div>
    </template>
  </div>
</template>

<style scoped>
.wb-head {
  display: flex;
  gap: var(--s-4);
  align-items: flex-end;
  justify-content: space-between;
  flex-wrap: wrap;
}

.wb-head__left {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  min-width: 0;
}

.wb-crumb {
  font-size: var(--fs-sm);
}

.wb-head__title {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  flex-wrap: wrap;
}

.wb-pct {
  font-size: var(--fs-xl);
  font-weight: 700;
  color: var(--accent);
}

.wb-sub {
  display: flex;
  gap: var(--s-2);
  flex-wrap: wrap;
  font-size: var(--fs-sm);
}

.wb-bad {
  color: var(--danger);
  font-weight: 600;
}

.wb-overview {
  padding: var(--s-4) var(--s-5);
}

.wb-parts {
  display: grid;
  gap: var(--s-3);
  grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr));
}

.wb-live {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
  border-color: var(--accent-border);
  background: var(--accent-soft);
}

.wb-tabs {
  display: flex;
  gap: var(--s-2);
  border-bottom: 1px solid var(--border);
  padding-bottom: var(--s-2);
  flex-wrap: wrap;
}

.wb-tab {
  display: inline-flex;
  gap: var(--s-2);
  align-items: center;
  padding: var(--s-2) var(--s-4);
  border: 1px solid transparent;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-muted);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.wb-tab:hover {
  background: var(--surface-2);
  color: var(--text);
}

.wb-tab--on {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
}

.wb-tab__badge {
  padding: 0 0.4rem;
  border-radius: var(--r-full);
  background: var(--surface);
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums;
}

.wb-stats {
  flex-wrap: wrap;
}

.wb-mission {
  margin-left: auto;
  font-size: var(--fs-sm);
}

.wb-actionbar {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  padding: var(--s-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-md);
  background: var(--surface-2);
}

.wb-select {
  width: auto;
  min-width: 8rem;
  min-height: 2rem;
}

.wb-select-xs {
  width: auto;
  min-width: 3.6rem;
  min-height: 2rem;
}

.wb-inline {
  display: inline-flex;
  gap: var(--s-2);
  align-items: center;
  font-size: var(--fs-sm);
  cursor: pointer;
}

.wb-chapters {
  display: flex;
  flex-direction: column;
  gap: var(--s-4);
}

.wb-chapter__title {
  margin-bottom: var(--s-2);
  font-size: var(--fs-md);
  color: var(--text-muted);
}

.wb-tlist {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  overflow: hidden;
}

.wb-titem {
  display: flex;
  gap: var(--s-2);
  align-items: center;
  padding: var(--s-2) var(--s-3);
  background: var(--surface);
  font-size: var(--fs-sm);
}

.wb-titem + .wb-titem {
  border-top: 1px solid var(--border-subtle);
}

.wb-titem--muted {
  opacity: 0.65;
  background: var(--surface-2);
}

.wb-titem__name {
  flex: 1 1 auto;
  min-width: 0;
}

.wb-titem__dur {
  flex: none;
  font-size: var(--fs-xs);
}

.wb-quiz {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  padding: var(--s-3) var(--s-4);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface-2);
}

.wb-quiz__head {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  flex-wrap: wrap;
}

.wb-quiz__info {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-width: 0;
}

.wb-quiz__reason {
  font-size: var(--fs-xs);
}

.wb-qlist {
  margin: var(--s-2) 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
}

.wb-qitem {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  padding: var(--s-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  background: var(--surface);
  font-size: var(--fs-sm);
}

.wb-qitem__head {
  display: flex;
  gap: var(--s-2);
  align-items: baseline;
  flex-wrap: wrap;
}

.wb-qitem__title {
  font-weight: 550;
}

.wb-qitem__opts {
  display: flex;
  gap: var(--s-3);
  flex-wrap: wrap;
  font-size: var(--fs-xs);
}

.wb-qitem__ans {
  display: flex;
  gap: var(--s-2);
  align-items: center;
  flex-wrap: wrap;
}

.wb-alist {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  overflow: hidden;
}

.wb-alist > :deep(li + li) {
  border-top: 1px solid var(--border-subtle);
}

.wb-learn {
  align-items: flex-end;
}

.wb-num {
  width: 6rem;
}

.wb-hist {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  padding: var(--s-3) var(--s-4);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  background: var(--surface-2);
}

.wb-hist__msg {
  font-size: var(--fs-sm);
}

.wb-hist__logs summary {
  cursor: pointer;
  font-size: var(--fs-xs);
}

.wb-pre {
  margin: var(--s-2) 0 0;
  max-height: 12rem;
  overflow: auto;
  padding: var(--s-2);
  border-radius: var(--r-xs);
  background: #0d1220;
  color: #cbd5e1;
  font-size: 0.72rem;
  white-space: pre-wrap;
}
</style>
