<script setup lang="ts">
/**
 * 课程列表。搜索、平台筛选、排序三件事都放在这一页，因为它们互相影响——
 * 分开放在不同页会让用户来回跳。
 *
 * 路由 ``/courses/:platform/:id`` 复用这个组件，进去只显示那一门课。
 */
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'

import CourseCard from '@/components/CourseCard.vue'
import EmptyState from '@/components/EmptyState.vue'
import NoteBanner from '@/components/NoteBanner.vue'
import PageSkeleton from '@/components/PageSkeleton.vue'
import { toast } from '@/composables/useToast'
import type { CourseView } from '@/api/types'
import { useCatalogStore } from '@/stores/catalog'
import { SORT_LABEL, useDashboardStore, type SortKey } from '@/stores/dashboard'
import { useTasksStore } from '@/stores/tasks'

const dash = useDashboardStore()
const catalog = useCatalogStore()
const tasks = useTasksStore()

const SORTS = Object.keys(SORT_LABEL) as SortKey[]

const batchMode = ref(false)
const selectedKeys = ref<string[]>([])

const list = computed(() => dash.visibleCourses)
const chaoxingVisible = computed(() => list.value.filter((c) => c.platform === 'chaoxing'))
const selectedCourses = computed(() =>
  list.value.filter((c) => c.platform === 'chaoxing' && selectedKeys.value.includes(c.key)),
)

const filtering = computed(() => Boolean(dash.query.trim()) || Boolean(dash.coursePlatformFilter))

const emptyTitle = computed(() =>
  filtering.value ? '没有符合条件的课程' : '还没有课程数据',
)

const emptyBody = computed(() =>
  filtering.value ? '换个关键词，或者清掉筛选条件。' : '先绑定账号并同步一次。',
)

function toggleBatchMode(): void {
  batchMode.value = !batchMode.value
  if (!batchMode.value) selectedKeys.value = []
}

function toggleSelect(course: CourseView): void {
  if (course.platform !== 'chaoxing') return
  if (selectedKeys.value.includes(course.key)) {
    selectedKeys.value = selectedKeys.value.filter((k) => k !== course.key)
  } else {
    selectedKeys.value = [...selectedKeys.value, course.key]
  }
}

function selectAllChaoxing(): void {
  selectedKeys.value = chaoxingVisible.value.map((c) => c.key)
}

async function enqueueBatch(kind: 'writeback' | 'quiz' | 'learning'): Promise<void> {
  const picked = selectedCourses.value
  if (!picked.length) return
  const items = picked.map((course) => ({
    kind,
    options:
      kind === 'writeback'
        ? {
            platform: 'chaoxing',
            course_id: course.id,
            course_name: course.name,
            apply: true,
            mode: 'browser',
            speed: 1,
            workers: 2,
            headless: true,
            auto_unlock: true,
          }
        : kind === 'quiz'
          ? { platform: 'chaoxing', course_id: course.id, course_name: course.name, apply: true }
          : { platform: 'chaoxing', course_id: course.id, course_name: course.name, apply: true, times: 1, limit: 5 },
  }))
  const created = await tasks.startBatch(items)
  if (created.length) {
    selectedKeys.value = []
    batchMode.value = false
  }
}

async function hide(course: CourseView): Promise<void> {
  try {
    await dash.hideCourse(course.key)
    selectedKeys.value = selectedKeys.value.filter((k) => k !== course.key)
    toast.ok(`已隐藏「${course.name}」`, '它和它的作业不再出现在总览与待办里。可以在「已隐藏课程」里恢复。')
  } catch (err) {
    toast.error('隐藏失败', err instanceof Error ? err.message : String(err))
  }
}

async function refreshOne(course: CourseView): Promise<void> {
  try {
    await dash.refreshCourse(course)
    toast.ok(`已刷新「${course.name}」`, '单门课进度与作业已更新。')
  } catch (err) {
    toast.error('刷新失败', err instanceof Error ? err.message : String(err))
  }
}

onMounted(() => {
  void dash.load()
  void catalog.load()
})
</script>

<template>
  <div class="stack">
    <header class="head">
      <div>
        <h1>课程</h1>
        <p class="muted">
          共 {{ dash.courses.length }} 门；当前显示 {{ list.length }} 门。点课程名或「工作台」进入单课预览与操作。
        </p>
      </div>
      <div class="row">
        <button
          v-if="chaoxingVisible.length"
          type="button"
          class="btn btn--sm"
          :class="batchMode ? 'btn--primary' : ''"
          @click="toggleBatchMode"
        >
          {{ batchMode ? '退出批量操作' : '批量入队' }}
        </button>
        <RouterLink class="btn btn--ghost btn--sm" to="/hidden">
          已隐藏课程<span v-if="dash.hiddenCount" class="hidden-num">{{ dash.hiddenCount }}</span>
        </RouterLink>
      </div>
    </header>

    <div class="toolbar">
      <div class="search">
        <span class="search__icon" aria-hidden="true">⌕</span>
        <input
          v-model="dash.query"
          class="input search__input"
          type="search"
          placeholder="搜索课程 / 教师 / 作业标题…"
          aria-label="搜索课程"
        />
      </div>

      <label class="field toolbar__sort">
        <span class="sr-only">排序方式</span>
        <select v-model="dash.sortKey" class="select" aria-label="排序方式">
          <option v-for="key in SORTS" :key="key" :value="key">{{ SORT_LABEL[key] }}</option>
        </select>
      </label>

      <button v-if="filtering" type="button" class="btn btn--ghost btn--sm" @click="dash.clearFilters()">
        清除筛选
      </button>

      <span class="spacer" />

      <div class="chips" role="group" aria-label="按平台筛选">
        <button
          type="button"
          class="chipbtn"
          :aria-pressed="!dash.coursePlatformFilter"
          @click="dash.coursePlatformFilter = ''"
        >
          全部平台
          <span class="chipbtn__num">{{ dash.courses.length }}</span>
        </button>
        <button
          v-for="item in dash.availablePlatforms"
          :key="item.id"
          type="button"
          class="chipbtn"
          :aria-pressed="dash.coursePlatformFilter === item.id"
          @click="dash.coursePlatformFilter = dash.coursePlatformFilter === item.id ? '' : item.id"
        >
          <i class="dot" :style="{ '--dot': catalog.color(item.id) }" aria-hidden="true" />
          {{ item.name }}
          <span class="chipbtn__num">{{ item.count }}</span>
        </button>
      </div>
    </div>

    <NoteBanner
      v-if="dash.error"
      tone="danger"
      title="读取课程数据失败"
      :body="dash.error"
    >
      <button type="button" class="btn btn--sm" style="margin-top: var(--s-2)" @click="dash.load()">
        重试
      </button>
    </NoteBanner>

    <PageSkeleton
      v-if="dash.loading && !dash.hasData"
      :kpis="0"
      :rows="6"
      grid
      label="正在同步课程"
    />

    <EmptyState
      v-else-if="!list.length"
      icon="▤"
      :title="emptyTitle"
      :body="emptyBody"
    >
      <RouterLink v-if="!filtering" class="btn btn--primary" to="/accounts">
        绑定账号
      </RouterLink>
      <button v-else type="button" class="btn" @click="dash.clearFilters()">
        清除筛选
      </button>
    </EmptyState>

    <div v-else class="grid">
      <CourseCard
        v-for="course in list"
        :key="course.key || course.platform + ':' + course.id"
        class="reveal cv-auto"
        :course="course"
        :busy="dash.hiding === course.key"
        :refreshing="dash.refreshingCourse === course.key"
        :selectable="batchMode && course.platform === 'chaoxing'"
        :selected="selectedKeys.includes(course.key)"
        @hide="hide"
        @refresh="refreshOne"
        @toggle-select="toggleSelect"
      />
    </div>

    <!-- 批量多选底部操作条 -->
    <div v-if="batchMode" class="batchbar card">
      <div class="row">
        <strong>已选 {{ selectedCourses.length }} / {{ chaoxingVisible.length }} 门超星课</strong>
        <button type="button" class="btn btn--ghost btn--sm" @click="selectAllChaoxing">全选超星</button>
        <button
          v-if="selectedCourses.length"
          type="button"
          class="btn btn--ghost btn--sm"
          @click="selectedKeys = []"
        >
          清空
        </button>
      </div>
      <div class="row">
        <button
          type="button"
          class="btn btn--primary btn--sm"
          :disabled="!selectedCourses.length"
          @click="enqueueBatch('writeback')"
        >
          批量上报任务点
        </button>
        <button
          type="button"
          class="btn btn--sm"
          :disabled="!selectedCourses.length"
          @click="enqueueBatch('quiz')"
        >
          批量测验答题
        </button>
        <button
          type="button"
          class="btn btn--sm"
          :disabled="!selectedCourses.length"
          @click="enqueueBatch('learning')"
        >
          批量刷学习次数
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.head {
  display: flex;
  gap: var(--s-4);
  align-items: flex-end;
  justify-content: space-between;
  flex-wrap: wrap;
}

.hidden-num {
  margin-left: 0.4em;
  padding: 0 0.45em;
  border-radius: 999px;
  background: var(--surface-2);
  color: var(--text-muted);
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums;
}

.toolbar {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  flex-wrap: wrap;
  padding: var(--s-3);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface);
}

.search {
  position: relative;
  flex: 1 1 16rem;
  min-width: 12rem;
}

.search__icon {
  position: absolute;
  left: var(--s-3);
  top: 50%;
  transform: translateY(-50%);
  color: var(--text-faint);
  pointer-events: none;
}

.search__input {
  padding-left: 2.1rem;
}

.toolbar__sort {
  flex: none;
  min-width: 11rem;
}

.chips {
  display: flex;
  gap: var(--s-2);
  flex-wrap: wrap;
}

.chipbtn {
  display: inline-flex;
  gap: var(--s-2);
  align-items: center;
  padding: 0.15rem var(--s-3);
  border: 1px solid var(--border);
  border-radius: var(--r-full);
  background: var(--surface-2);
  color: var(--text-muted);
  font: inherit;
  font-size: var(--fs-sm);
  cursor: pointer;
}

.chipbtn:hover {
  border-color: var(--border-strong);
  color: var(--text);
}

.chipbtn[aria-pressed='true'] {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}

.chipbtn__num {
  padding: 0 0.32rem;
  border-radius: var(--r-full);
  background: var(--surface-3);
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums;
}

.grid {
  display: grid;
  gap: var(--s-4);
  grid-template-columns: repeat(auto-fit, minmax(23rem, 1fr));
  align-items: start;
}

@media (max-width: 640px) {
  .grid {
    grid-template-columns: 1fr;
  }
}

.batchbar {
  position: sticky;
  bottom: var(--s-4);
  z-index: 20;
  display: flex;
  gap: var(--s-3);
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  padding: var(--s-3) var(--s-4);
  border-color: var(--accent-border);
  box-shadow: var(--shadow-3);
}
</style>
