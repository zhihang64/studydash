import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { api } from '@/api/client'
import type { PayloadView, TaskView } from '@/api/types'
import { useDashboardStore } from '@/stores/dashboard'
import { useTasksStore } from '@/stores/tasks'
import { formatDuration, percentText, toPercent } from '@/utils/format'

// Node 环境下提供最小 window 定时器垫片
if (typeof globalThis.window === 'undefined') {
  ;(globalThis as unknown as { window: typeof globalThis }).window = globalThis
}

function makeTask(overrides: Partial<TaskView> = {}): TaskView {
  return {
    id: 't_1',
    kind: 'writeback',
    state: 'running',
    progress: 0.4,
    message: '上报中',
    meta: { course_id: '101', course_name: '高等数学', platform: 'chaoxing' },
    created_at: '2026-12-29T10:00:00+08:00',
    started_at: '2026-12-29T10:00:01+08:00',
    ended_at: null,
    cancel_requested: false,
    result: null,
    error: null,
    ...overrides,
  }
}

describe('utils/format', () => {
  it('handles 0% accurately instead of treating 0 as missing', () => {
    expect(toPercent(0)).toBe(0)
    expect(percentText(0)).toBe('0%')
    expect(percentText(0.667)).toBe('66.7%')
    expect(percentText(null)).toBe('—')
  })

  it('formats durations cleanly', () => {
    expect(formatDuration(45)).toBe('45 秒')
    expect(formatDuration(125)).toBe('2 分 5 秒')
    expect(formatDuration(3600)).toBe('1 小时')
  })
})

describe('stores/dashboard', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('counts timeline assignments per platform (not course count) and resolves multi-term keys', async () => {
    const mockPayload: PayloadView = {
      meta: {
        version: 1,
        generated_at: '2026-12-29T12:00:00+08:00',
        mode: 'live',
        readonly: true,
        warnings: [],
      },
      overview: {
        courses: 2,
        platforms: 1,
        avg_progress: 0.5,
        pending: 3,
        overdue: 1,
        due_soon: 1,
        done: 0,
        alert_days: 3,
        has_progress: true,
      },
      platforms: [],
      courses: [
        {
          key: 'icourse163:c1:term-2025',
          term_id: 'term-2025',
          platform: 'icourse163',
          platform_name: '中国大学 MOOC',
          id: 'c1',
          name: '数据结构（旧学期）',
          teacher: '',
          term: '2025秋',
          url: '',
          progress: 1,
          ratio: 1,
          progress_parts: [],
          pending: 0,
          overdue: 0,
          done: 0,
          next_due: null,
          next_due_title: '',
          last_active: null,
          assignments: [],
          flag: 'done',
          has_data: true,
        },
        {
          key: 'icourse163:c1:term-2026',
          term_id: 'term-2026',
          platform: 'icourse163',
          platform_name: '中国大学 MOOC',
          id: 'c1',
          name: '数据结构（新学期）',
          teacher: '',
          term: '2026春',
          url: '',
          progress: 0.2,
          ratio: 0.2,
          progress_parts: [],
          pending: 3,
          overdue: 1,
          done: 0,
          next_due: null,
          next_due_title: '',
          last_active: null,
          assignments: [],
          flag: 'overdue',
          has_data: true,
        },
      ],
      timeline: [
        {
          uid: 'a1',
          id: '1',
          title: '作业1',
          course: '数据结构',
          course_id: 'c1',
          platform: 'icourse163',
          platform_name: '中国大学 MOOC',
          kind: 'homework',
          kind_label: '作业',
          status: 'pending',
          due: null,
          days_left: -1,
          state: 'overdue',
          state_label: '已逾期',
          score: null,
          max_score: null,
          url: '',
          detail: '',
        },
        {
          uid: 'a2',
          id: '2',
          title: '作业2',
          course: '数据结构',
          course_id: 'c1',
          platform: 'icourse163',
          platform_name: '中国大学 MOOC',
          kind: 'homework',
          kind_label: '作业',
          status: 'pending',
          due: null,
          days_left: 2,
          state: 'urgent',
          state_label: '3 天内',
          score: null,
          max_score: null,
          url: '',
          detail: '',
        },
        {
          uid: 'a3',
          id: '3',
          title: '作业3',
          course: '数据结构',
          course_id: 'c1',
          platform: 'icourse163',
          platform_name: '中国大学 MOOC',
          kind: 'homework',
          kind_label: '作业',
          status: 'pending',
          due: null,
          days_left: 5,
          state: 'soon',
          state_label: '7 天内',
          score: null,
          max_score: null,
          url: '',
          detail: '',
        },
      ],
      accounts: [],
    }
    vi.spyOn(api, 'payload').mockResolvedValueOnce(mockPayload)

    const dash = useDashboardStore()
    await dash.load()

    expect(dash.timelinePlatforms).toEqual([{ id: 'icourse163', name: '中国大学 MOOC', count: 3 }])
    expect(dash.courseById('icourse163', 'c1', 'icourse163:c1:term-2026')?.name).toBe('数据结构（新学期）')
    expect(dash.courseById('icourse163', 'c1', 'icourse163:c1:term-2025')?.name).toBe('数据结构（旧学期）')
  })
})

describe('stores/tasks', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.restoreAllMocks()
  })

  it('hydrates history in newest-first order and links tasks to courses via meta', async () => {
    const newest = makeTask({
      id: 't_new',
      state: 'done',
      progress: 1,
      meta: { course_id: '101', course_name: '高等数学' },
      result: { applied: true, counts: { total: 4, done: 4, failed: 0 } },
    })
    const older = makeTask({
      id: 't_old',
      kind: 'quiz',
      state: 'done',
      progress: 1,
      meta: { course_id: '101', course_name: '高等数学' },
      result: { applied: true, counts: { total: 2, done: 1, failed: 1 } },
    })
    vi.spyOn(api, 'tasks').mockResolvedValueOnce({ tasks: [newest, older] })

    const store = useTasksStore()
    await store.hydrate()

    expect(store.all.map((t) => t.id)).toEqual(['t_new', 't_old'])
    expect(store.displayTitle(newest)).toBe('任务点上报 · 高等数学')
    expect(store.latestTaskForCourse('101')?.id).toBe('t_new')
    expect(store.latestTaskForCourse('101', 'quiz')?.id).toBe('t_old')
    expect(store.tasksForCourse('101')).toHaveLength(2)
    expect(store.completionTone(newest)).toBe('ok')
    expect(store.completionTone(older)).toBe('warn')
  })
})
