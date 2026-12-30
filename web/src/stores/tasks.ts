/**
 * 任务：唯一会「跑得很久」的东西。
 *
 * 进度有两条路，都实现：SSE 流（快、省请求）与轮询（公司网络里 SSE 常被代理掐掉）。
 * 先试流，流断了**自动降级**到轮询——用户不该因为网络环境不同就得换个用法。
 *
 * 任务快照里没有 ``options``（后端承诺密码不进快照），所以这个 store 也从不
 * 保存提交过的表单内容。
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { ApiError, api, streamTask } from '@/api/client'
import type { TaskLogLine, TaskView } from '@/api/types'
import { useAccountsStore } from './accounts'
import { useDashboardStore } from './dashboard'
import { toast } from '@/composables/useToast'

export const TERMINAL_STATES = ['done', 'failed', 'cancelled'] as const

export const TASK_STATE_LABEL: Record<string, string> = {
  queued: '排队中',
  running: '进行中',
  done: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

const POLL_MS = 1200
const MAX_LOG_LINES = 400
const MAX_HISTORY = 20

/**
 * 一个被跟踪的任务。名字不能叫 `Record`——那会遮蔽掉 TypeScript 的
 * `Record<K, V>` 工具类型，本文件里所有 `Record<string, string>` 都会静默变成
 * 这个接口，报出来的错还是「Record 不是泛型」，跟真正的毛病差得很远。
 */
interface TrackedTask {
  task: TaskView
  logs: TaskLogLine[]
  /** SSE 断了以后改成轮询；界面据此显示「实时连接已断开，改用轮询」 */
  degraded: boolean
}

export const useTasksStore = defineStore('tasks', () => {
  const records = ref<TrackedTask[]>([])
  const streams = new Map<string, () => void>()
  const timers = new Map<string, number>()
  /** 已经触发过结束回调的任务 id，避免 SSE 的 task/done 与轮询重复弹窗或重复同步。 */
  const finishedIds = new Set<string>()
  /** 任务抽屉开关（全局唯一，任何页面都能打开查看实时日志与取消任务）。 */
  const panelOpen = ref(false)
  /** 记录前端发起单门课写操作时的 (taskId -> { courseId, kind })，切页不丢卡片进度条。 */
  const courseLinks = ref<Record<string, { courseId: string; kind: string }>>({})
  /** 最近一次完成的任务，登录面板据此显示成功结果。 */
  const lastFinishedId = ref('')

  const all = computed(() => records.value.map((r) => r.task))
  /** 还没跑完的任务。外面只关心任务本身，不关心我们怎么跟踪它。 */
  const active = computed(() =>
    records.value.filter((r) => !isFinished(r.task)).map((r) => r.task),
  )
  const queuedCount = computed(() =>
    records.value.filter((r) => r.task.state === 'queued').length,
  )
  const busy = computed(() => active.value.length > 0)

  function openPanel(): void {
    panelOpen.value = true
  }

  function closePanel(): void {
    panelOpen.value = false
  }

  function togglePanel(): void {
    panelOpen.value = !panelOpen.value
  }

  function isFinished(task: TaskView): boolean {
    return (TERMINAL_STATES as readonly string[]).includes(task.state)
  }

  function find(id: string): TrackedTask | undefined {
    return records.value.find((r) => r.task.id === id)
  }

  function trimRecords(list: TrackedTask[]): TrackedTask[] {
    if (list.length <= MAX_HISTORY) return list
    const running = list.filter((r) => !isFinished(r.task))
    const done = list.filter((r) => isFinished(r.task))
    const keepDone = Math.max(0, MAX_HISTORY - running.length)
    return [...running, ...done.slice(0, keepDone)]
  }

  function upsert(task: TaskView, logs?: TaskLogLine[], append = false): void {
    const existing = find(task.id)
    if (existing) {
      existing.task = task
      if (logs) existing.logs = logs.slice(-MAX_LOG_LINES)
      return
    }
    const entry: TrackedTask = {
      task,
      logs: logs ? logs.slice(-MAX_LOG_LINES) : [],
      degraded: false,
    }
    const next = append ? [...records.value, entry] : [entry, ...records.value]
    records.value = trimRecords(next)
  }

  function appendLog(id: string, line: TaskLogLine): void {
    const record = find(id)
    if (!record) return
    record.logs = [...record.logs, line].slice(-MAX_LOG_LINES)
  }

  function courseIdOf(task: TaskView): string {
    return String(task.meta?.course_id || courseLinks.value[task.id]?.courseId || '')
  }

  function latestTaskForCourse(courseId: string, kind?: string): TaskView | null {
    for (const record of records.value) {
      if (courseIdOf(record.task) !== courseId) continue
      if (kind && record.task.kind !== kind) continue
      return record.task
    }
    return null
  }

  function tasksForCourse(courseId: string): TrackedTask[] {
    return records.value.filter((r) => courseIdOf(r.task) === courseId)
  }

  function displayTitle(task: TaskView): string {
    const base = label(task.kind)
    const courseName = task.meta?.course_name
    return courseName ? `${base} · ${courseName}` : base
  }

  /* ------------------------------------------------------------------ 订阅 */

  function stopStream(id: string): void {
    const close = streams.get(id)
    if (close) {
      close()
      streams.delete(id)
    }
    const timer = timers.get(id)
    if (timer !== undefined) {
      window.clearTimeout(timer)
      timers.delete(id)
    }
  }

  function finishOnce(task: TaskView): void {
    if (finishedIds.has(task.id)) return
    finishedIds.add(task.id)
    onFinished(task)
  }

  function subscribe(id: string): void {
    stopStream(id)

    const close = streamTask(id, {
      onTask: (task) => {
        upsert(task, task.logs)
        // 关键：后端 SSE 在任务结束时会先发 event: task（state=done/failed/cancelled），
        // 再发 event: done。若在 onTask 就看到终态，必须同步触发 finishOnce，
        // 绝不能只 stopStream 导致 onDone 被截断、toast 与看板刷新全部静默丢失。
        if (isFinished(task)) {
          stopStream(id)
          finishOnce(task)
        }
      },
      onLog: (line) => {
        appendLog(id, line)
      },
      onDone: (task) => {
        upsert(task, task.logs)
        stopStream(id)
        finishOnce(task)
      },
      onError: () => {
        // 流连不上或提前断开。无缝降级到轮询，绝不把任务丢在永久进行中的死状态。
        const record = find(id)
        if (record && !isFinished(record.task)) {
          record.degraded = true
          poll(id)
        }
      },
    })
    streams.set(id, close)
  }

  function poll(id: string): void {
    if (timers.has(id)) return
    const tick = async () => {
      timers.delete(id)
      const current = find(id)
      if (!current || isFinished(current.task)) return
      try {
        const task = await api.task(id)
        upsert(task, task.logs)
        if (isFinished(task)) {
          stopStream(id)
          finishOnce(task)
          return
        }
      } catch (err) {
        if (err instanceof ApiError && err.code === 'not_found') {
          // 后端已清理该任务记录，停止轮询避免死循环
          stopStream(id)
          return
        }
        // 单次网络抖动继续轮询，别把任务抛弃
      }
      timers.set(id, window.setTimeout(tick, POLL_MS))
    }
    timers.set(id, window.setTimeout(tick, POLL_MS))
  }

  /* ------------------------------------------------------------------ 生命周期 */

  function onFinished(task: TaskView): void {
    lastFinishedId.value = task.id
    if (task.state === 'done') {
      const summary = describeResult(task)
      const tone = completionTone(task)
      if (tone === 'warn') toast.warn(`${label(task.kind)}未完全通过`, summary)
      else if (tone === 'info') toast.info(`${label(task.kind)}结束`, summary)
      else toast.ok(`${label(task.kind)}完成`, summary)
    } else if (task.state === 'failed') {
      toast.error(`${label(task.kind)}失败`, task.error?.message || task.message || '没有更多信息')
    } else if (task.state === 'cancelled') {
      toast.info(`${label(task.kind)}已取消`, '')
    }
    void refreshAfter(task)
  }

  function completionTone(task: TaskView): 'ok' | 'warn' | 'info' {
    if (!['writeback', 'quiz', 'learning'].includes(task.kind)) return 'ok'
    const result = task.result ?? {}
    if (!result.applied) return 'ok'
    const counts = (result.counts ?? {}) as { total?: number; done?: number; failed?: number }
    const total = counts.total ?? 0
    const done = counts.done ?? 0
    const failed = counts.failed ?? 0
    if (total === 0) return 'info'
    if (done === 0 && failed > 0) return 'warn'
    if (failed > 0) return 'warn'
    return 'ok'
  }

  /** 登录成功了自动触发一次该账号同步；抓取/写回/测验成功后刷新看板数据。 */
  async function refreshAfter(task: TaskView): Promise<void> {
    if (task.state !== 'done') return
    try {
      if (task.kind.startsWith('login_')) {
        await useAccountsStore().load()
        const acct = (task.result?.account ?? {}) as { platform?: string; label?: string }
        const alreadyFetching = active.value.some((t) => t.kind === 'fetch')
        if (!alreadyFetching && acct.platform) {
          await start('fetch', {
            only: [acct.platform],
            ...(acct.label ? { label: acct.label } : {}),
          })
        } else {
          await useDashboardStore().load()
        }
      } else if (task.kind === 'fetch') {
        await Promise.all([useDashboardStore().load(), useAccountsStore().load()])
      } else if (task.kind === 'writeback' || task.kind === 'quiz') {
        const result = task.result ?? {}
        if (result.applied) await useDashboardStore().load()
      }
    } catch {
      // 刷新失败由各 store 自行记录错误态，不产生未捕获 Promise 拒绝
    }
  }

  function describeResult(task: TaskView): string {
    const result = task.result ?? {}
    if (task.kind === 'fetch') {
      const summary = result.summary as
        | { courses?: number; pending?: number; overdue?: number }
        | undefined
      if (summary) {
        const parts = [`${summary.courses ?? 0} 门课`]
        if (summary.pending) parts.push(`${summary.pending} 项待办`)
        if (summary.overdue) parts.push(`逾期 ${summary.overdue} 项`)
        return parts.join(' · ')
      }
    }
    if (task.kind.startsWith('login_')) {
      const account = result.account as { label?: string; uid?: string } | undefined
      if (account?.label) {
        return account.uid ? `账号「${account.label}」（uid ${account.uid}）` : `账号「${account.label}」`
      }
    }
    if (task.kind === 'probe') {
      const traces = result.traces as unknown[] | undefined
      return traces ? `留档了 ${traces.length} 条请求` : ''
    }
    if (task.kind === 'writeback') {
      const counts = result.counts as
        | { done?: number; failed?: number; total?: number; requests?: number }
        | undefined
      if (counts) {
        if (!counts.total) return '没有需要上报的任务点'
        const verb = result.applied ? '已上报' : '演练通过'
        const parts = [`${verb} ${counts.done ?? 0}/${counts.total} 个`]
        if (counts.failed) parts.push(`未通过 ${counts.failed} 个`)
        // 后端把新的任务点计数直接写回了看板数据，这里顺手告诉用户「不用再抓取」。
        if (result.sync) parts.push('看板已同步')
        return parts.join(' · ')
      }
    }
    if (task.kind === 'quiz') {
      const counts = result.counts as
        | { total?: number; done?: number; failed?: number; questions?: number; answered?: number }
        | undefined
      if (counts) {
        if (!counts.total) return '没有待做的章节测验（已完成的测验会自动跳过）'
        if (!result.applied) {
          return `演练 ${counts.total} 份测验 · 答出 ${counts.answered ?? 0}/${counts.questions ?? 0} 题`
        }
        const parts = [
          `已交卷 ${counts.done ?? 0}/${counts.total} 份（答出 ${counts.answered ?? 0}/${counts.questions ?? 0} 题）`,
        ]
        if (counts.failed) parts.push(`未交卷/未通过 ${counts.failed} 份`)
        if (result.sync) parts.push('看板已同步')
        return parts.join(' · ')
      }
    }
    if (task.kind === 'learning') {
      const counts = result.counts as { total?: number; done?: number; failed?: number } | undefined
      if (counts) {
        if (!counts.total) return '没有可访问的章节'
        const verb = result.applied ? '已刷' : '演练'
        const parts = [`${verb} ${result.applied ? (counts.done ?? 0) : counts.total}/${counts.total} 次`]
        if (counts.failed) parts.push(`失败 ${counts.failed} 次`)
        return parts.join(' · ')
      }
    }
    return ''
  }

  const KIND_LABEL: Record<string, string> = {
    login_qr: '扫码登录',
    login_password: '密码登录',
    login_cookie: 'Cookie 登录',
    login_browser: '读取浏览器会话',
    login_live: '浏览器登录',
    fetch: '同步学业数据',
    probe: '接口探测',
    writeback: '任务点上报',
    quiz: '章节测验答题',
    learning: '刷章节学习次数',
  }

  function label(kind: string): string {
    return KIND_LABEL[kind] ?? kind
  }

  /* ------------------------------------------------------------------ 动作 */

  async function start(kind: string, options: Record<string, unknown> = {}): Promise<TaskView | null> {
    try {
      const { task } = await api.createTask(kind, options)
      const courseId = typeof options.course_id === 'string' ? options.course_id.trim() : ''
      if (courseId) {
        courseLinks.value = { ...courseLinks.value, [task.id]: { courseId, kind } }
      }
      upsert(task)
      subscribe(task.id)
      return task
    } catch (err) {
      if (err instanceof ApiError && err.code === 'busy') {
        const runningId = typeof err.detail?.task_id === 'string' ? err.detail.task_id : ''
        if (runningId) {
          try {
            const existing = await api.task(runningId)
            upsert(existing, existing.logs)
            if (!isFinished(existing)) subscribe(existing.id)
            openPanel()
            toast.info(`「${label(kind)}」正在运行中`, '已为你打开任务进度面板。')
            return existing
          } catch {
            // 取不到现有任务快照时退回常规错误提示
          }
        }
      }
      const message = err instanceof Error ? err.message : String(err)
      toast.error(`没法开始「${label(kind)}」`, message)
      return null
    }
  }

  async function startBatch(
    items: { kind: string; options: Record<string, unknown> }[],
  ): Promise<TaskView[]> {
    if (!items.length) return []
    try {
      const { tasks: created } = await api.createTasksBatch(items)
      created.forEach((task) => {
        const cid = typeof task.meta?.course_id === 'string' ? task.meta.course_id : ''
        if (cid) {
          courseLinks.value = { ...courseLinks.value, [task.id]: { courseId: cid, kind: task.kind } }
        }
        upsert(task)
        if (!isFinished(task)) subscribe(task.id)
      })
      if (created.length) {
        openPanel()
        toast.ok(`已加入 ${created.length} 个任务到后台队列`, '会按顺序自动执行，可随时取消排队项。')
      }
      return created
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      toast.error('批量入队失败', message)
      return []
    }
  }

  async function cancel(id: string): Promise<void> {
    const existing = find(id)
    if (existing?.task.cancel_requested) return
    try {
      const task = await api.cancelTask(id)
      upsert(task)
      if (isFinished(task)) {
        stopStream(id)
        finishOnce(task)
      } else {
        toast.info('已发出取消请求', '等待当前步骤安全停下…')
      }
    } catch (err) {
      toast.warn('取消失败', err instanceof Error ? err.message : String(err))
    }
  }

  function forget(id: string): void {
    stopStream(id)
    records.value = records.value.filter((r) => r.task.id !== id)
    if (id in courseLinks.value) {
      const next = { ...courseLinks.value }
      delete next[id]
      courseLinks.value = next
    }
  }

  function clearFinished(): void {
    const removed = new Set(
      records.value.filter((r) => isFinished(r.task)).map((r) => r.task.id),
    )
    removed.forEach((id) => stopStream(id))
    records.value = records.value.filter((r) => !removed.has(r.task.id))
    const nextLinks: Record<string, { courseId: string; kind: string }> = {}
    for (const [tid, link] of Object.entries(courseLinks.value)) {
      if (!removed.has(tid)) nextLinks[tid] = link
    }
    courseLinks.value = nextLinks
  }

  /** 页面刷新后把后端的任务历史捞回来（保持最新在前，不重放历史弹窗）。 */
  async function hydrate(): Promise<void> {
    try {
      const { tasks } = await api.tasks()
      // 后端已按最新在前排序，顺序追加保留原序
      tasks.forEach((task) => {
        if (isFinished(task)) finishedIds.add(task.id)
        upsert(task, task.logs, true)
      })
      tasks.filter((t) => !isFinished(t)).forEach((t) => subscribe(t.id))
    } catch {
      // 拉不到任务历史不影响看板
    }
  }

  function teardown(): void {
    Array.from(streams.keys()).forEach(stopStream)
    Array.from(timers.keys()).forEach(stopStream)
  }

  return {
    records,
    all,
    active,
    queuedCount,
    busy,
    panelOpen,
    lastFinishedId,
    openPanel,
    closePanel,
    togglePanel,
    isFinished,
    find,
    latestTaskForCourse,
    tasksForCourse,
    displayTitle,
    label,
    describeResult,
    completionTone,
    start,
    startBatch,
    cancel,
    forget,
    clearFinished,
    hydrate,
    teardown,
  }
})
