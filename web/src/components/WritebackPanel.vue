<script setup lang="ts">
/**
 * 任务点上报面板。
 *
 * 这是整个网页端**唯一会写平台数据**的地方，所以它跟别的面板长得不一样：
 *  - 默认是演练（``apply = false``），一个字节都不发出去，只把要发的东西算一遍。
 *  - 勾上「真的上报」还要再点一次确认，不是一次点击就写信。
 *  - 「逐分钟」会真的等，一分钟一次，所以必须能取消。
 *
 * 覆盖六类任务点：音视频（签名上报播放位置）、阅读/文档/图书（一次性 GET
 * 任务点接口）、直播（saveTimePc）。「范围」下拉只决定跑哪几类。
 *
 * 判定标准、签名算法、地址白名单全部在后端 ``writeback.py`` 里，
 * 这里只负责收集参数和显示结果，不做任何自己的判断。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import { toast } from '@/composables/useToast'
import { useAccountsStore } from '@/stores/accounts'
import { useTasksStore } from '@/stores/tasks'

import NoteBanner from './NoteBanner.vue'
import ProgressBar from './ProgressBar.vue'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: [] }>()

const tasks = useTasksStore()
const accounts = useAccountsStore()

/**
 * 只补哪几类任务点。空数组 = 全部。
 *
 * 后端 `_as_kinds` 把空值当成「全都要」，所以这里不用特意判断。
 */
const KIND_SCOPES: Record<string, string[]> = {
  all: [],
  media: ['video', 'audio'],
  text: ['read', 'document'],
  book: ['book'],
  live: ['live'],
}
const kindScope = ref<keyof typeof KIND_SCOPES>('all')

/** 真的上报。默认关——演练才是默认动作。 */
const apply = ref(false)
/** 上报策略：默认 browser（真实浏览器静音播放，过严风控课最稳）。 */
const mode = ref<'browser' | 'paced' | 'smart' | 'ramp'>('browser')
/** 真实浏览器是否后台静默播放（默认开；关掉会弹出可见 Edge/Chrome 窗口）。 */
const headless = ref(true)
/** 播放/心跳速率（1.0x 原速最稳）。 */
const speed = ref(1)
/** 闯关课自动重扫解锁下一章。 */
const autoUnlock = ref(true)
/** 0 = 不限。 */
const limit = ref(0)
/** 真实心跳模式下的单段基准秒数，默认 61.0 秒（略大于 60 秒步长避免触发超速判定）。 */
const interval = ref(61.0)
/** 课程名模糊过滤，空 = 全部。 */
const course = ref('')
/** 并发路数。超星同账号同时播多路视频会触发服务端 20 秒互斥踢停，默认 1 最稳。 */
const workers = ref(1)
/** 多超星账号时可选具体账号标签，空 = 自动挑首个已启用账号。 */
const accountLabel = ref('')

/** 点了「真的上报」之后要先过这一关。 */
const confirming = ref(false)
let confirmTimer = 0

const taskId = ref('')

const chaoxingAccounts = computed(() =>
  accounts.items.filter((a) => a.platform === 'chaoxing' && a.enabled),
)
const canRun = computed(() => chaoxingAccounts.value.length > 0 || accounts.has('chaoxing'))

const tracked = computed(() => (taskId.value ? tasks.find(taskId.value) : undefined))
const task = computed(() => tracked.value?.task ?? null)
const logs = computed(() => tracked.value?.logs ?? [])

const running = computed(() => {
  const t = task.value
  if (!t) return false
  return t.state === 'queued' || t.state === 'running'
})

const finished = computed(() => {
  const t = task.value
  return !!t && (t.state === 'done' || t.state === 'failed' || t.state === 'cancelled')
})

const statusPillClass = computed(() => {
  const t = task.value
  if (!t || running.value) return 'pill--accent'
  if (t.state === 'failed') return 'pill--danger'
  if (t.state === 'cancelled') return 'pill--neutral'
  if ((counts.value.failed ?? 0) > 0) return 'pill--warn'
  return 'pill--ok'
})

interface Counts {
  total?: number
  done?: number
  failed?: number
  skipped?: number
  requests?: number
}

const counts = computed<Counts>(() => {
  const result = task.value?.result
  if (!result) return {}
  const raw = result.counts
  return raw && typeof raw === 'object' ? (raw as Counts) : {}
})

const applied = computed(() => task.value?.result?.applied === true)

interface TargetRow {
  label?: string
  ok?: boolean | null
  reason?: string
  requests?: number
}

const targets = computed<TargetRow[]>(() => {
  const result = task.value?.result
  const raw = result?.targets
  return Array.isArray(raw) ? (raw as TargetRow[]).slice(0, 40) : []
})

/** 真实浏览器/心跳/智能模式下展示倍速，协议心跳模式额外展示间隔配置。 */
const showSpeed = computed(() => mode.value !== 'ramp')
const showInterval = computed(() => mode.value === 'paced' || mode.value === 'smart')

function start(): void {
  if (!canRun.value) {
    toast.warn('还没有学习通账号', '先去「账号」页绑一个，再回来上报。')
    return
  }
  if (apply.value && !confirming.value) {
    // 第一次点只是把确认按钮亮出来，不立刻发请求。
    confirming.value = true
    return
  }
  confirming.value = false
  void submit()
}

async function submit(): Promise<void> {
  const created = await tasks.start('writeback', {
    platform: 'chaoxing',
    ...(accountLabel.value ? { label: accountLabel.value } : {}),
    apply: apply.value,
    mode: mode.value,
    speed: speed.value,
    headless: headless.value,
    auto_unlock: autoUnlock.value,
    limit: limit.value > 0 ? limit.value : 0,
    interval: interval.value,
    course: course.value.trim(),
    kinds: [...(KIND_SCOPES[kindScope.value] ?? [])],
    workers: Math.max(1, Math.min(8, Number(workers.value) || 1)),
  })
  if (created) taskId.value = created.id
}

function cancel(): void {
  if (taskId.value) void tasks.cancel(taskId.value)
}

function close(): void {
  confirming.value = false
  window.clearTimeout(confirmTimer)
  // 任务已经结束时忘掉上一轮结果，下次打开面板是干净的；还在跑则保留 id 方便随时点回来继续看。
  if (!running.value) taskId.value = ''
  emit('close')
}

function onKeydown(event: KeyboardEvent): void {
  if (props.open && event.key === 'Escape') close()
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', onKeydown)
      // 若后台已有上报任务在跑，打开面板时直接接回它的实时进度。
      const activeWb = tasks.active.find((t) => t.kind === 'writeback')
      if (activeWb) taskId.value = activeWb.id
    } else {
      window.removeEventListener('keydown', onKeydown)
    }
  },
  { immediate: true },
)

watch(
  () => confirming.value,
  (value) => {
    window.clearTimeout(confirmTimer)
    if (!value) return
    // 8 秒内没确认就自己收回去，避免确认按钮一直亮着被误点。
    confirmTimer = window.setTimeout(() => {
      confirming.value = false
    }, 8000)
  },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  window.clearTimeout(confirmTimer)
})
</script>

<template>
  <div v-if="open" class="wb" role="dialog" aria-modal="true" aria-labelledby="wb-title">
    <div class="wb__backdrop" @click="close" />

    <section class="wb__panel card">
      <header class="card__head">
        <div>
          <h2 id="wb-title" class="card__title">上报任务点</h2>
          <p class="card__hint">
            只有这一项会写平台数据。剩下的都还是只读。
          </p>
        </div>
        <button type="button" class="btn btn--ghost btn--sm" @click="close">关掉</button>
      </header>

      <NoteBanner
        v-if="!canRun"
        tone="warn"
        title="还没有学习通账号"
        body="先去「账号」页扫码登录一个，再回来。"
        fix="这一步没法跳过：没有会话就没法签出上报地址。"
      />

      <div v-else class="wb__body">
        <!-- ---------- 参数 ---------- -->
        <fieldset class="wb__group" :disabled="running">
          <legend class="label">怎么跑</legend>

          <label class="field">
            <span class="label">上报策略</span>
            <select v-model="mode" class="input">
              <option value="browser">真实浏览器播放（推荐最稳：驱动本机 Edge/Chrome 静音播放官方播放器）</option>
              <option value="paced">纯协议心跳挂机（无需浏览器，部分严风控课可能只涨时长不判绿）</option>
              <option value="smart">协议智能降级（先递进快刷再心跳，高风险：严校验课可能打标锁定）</option>
              <option value="ramp">协议仅递进快刷（30% → 70% → 100%，数秒跳满，高风险）</option>
            </select>
          </label>

          <label v-if="mode === 'browser'" class="wb__check">
            <input v-model="headless" type="checkbox" />
            <span>
              后台静默播放（不弹出浏览器窗口）
              <em class="wb__em">取消勾选会弹出真实 Edge/Chrome 窗口，方便观察播放进度或手动完成验证码/人脸校验。</em>
            </span>
          </label>

          <label class="wb__check">
            <input v-model="autoUnlock" type="checkbox" />
            <span>
              闯关课自动重扫解锁后续章节
              <em class="wb__em">当前章节任务点完成后自动重拉章节树，继续推进新解锁章节（最多 5 轮）。</em>
            </span>
          </label>

          <div v-if="showSpeed" class="wb__grid">
            <label class="field">
              <span class="label">播放 / 挂机倍速</span>
              <select v-model.number="speed" class="input">
                <option :value="1">1.0x 原速（推荐最稳，不触发超速丢弃）</option>
                <option :value="1.5">1.5x（部分严校验课可能不认）</option>
                <option :value="2">2.0x（仅宽松课适用）</option>
              </select>
            </label>
            <label v-if="showInterval" class="field">
              <span class="label">心跳基准间隔（秒）</span>
              <input v-model.number="interval" class="input" type="number" min="15" max="120" step="0.1" />
              <span class="help">默认 61.0 秒（严格大于 60 秒上报步长，防止触发服务端超速校验）。</span>
            </label>
          </div>

          <div class="wb__grid">
            <label v-if="chaoxingAccounts.length > 1" class="field">
              <span class="label">学习通账号</span>
              <select v-model="accountLabel" class="input">
                <option value="">默认（首个已启用账号）</option>
                <option v-for="acc in chaoxingAccounts" :key="acc.label || '默认'" :value="acc.label || '默认'">
                  {{ acc.label || '默认' }}
                </option>
              </select>
              <span class="help">同平台绑了多个账号时指定给哪一个上报。</span>
            </label>

            <label class="field">
              <span class="label">范围</span>
              <select v-model="kindScope" class="input">
                <option value="all">全部任务点</option>
                <option value="media">只要音视频</option>
                <option value="text">只要阅读/文档</option>
                <option value="book">只要图书</option>
                <option value="live">只要直播</option>
              </select>
              <span class="help">
                音视频要按秒签名上报；阅读/文档/图书/直播是一次性提交任务点接口。
              </span>
            </label>

            <label class="field">
              <span class="label">最多处理几个任务点</span>
              <input v-model.number="limit" class="input" type="number" min="0" step="1" />
              <span class="help">0 = 不限。先填 1 试一轮最稳。</span>
            </label>

            <label class="field">
              <span class="label">只要课程名包含</span>
              <input v-model="course" class="input" type="text" placeholder="留空 = 全部课程" />
              <span class="help">按课程名模糊匹配，用来只补某一门。</span>
            </label>

            <label class="field">
              <span class="label">并发路数</span>
              <input
                v-model.number="workers"
                class="input"
                type="number"
                min="1"
                max="8"
                step="1"
              />
              <span class="help">
                同时挂机推进几个任务点（1~8）。真实心跳模式下开 4 路并发可直接将总挂机耗时压到四分之一。
              </span>
            </label>
          </div>
        </fieldset>

        <!-- ---------- 写不写 ---------- -->
        <div class="wb__write">
          <label class="wb__check wb__check--danger">
            <input v-model="apply" type="checkbox" :disabled="running" />
            <span>
              真的上报（关掉就是演练）
              <em class="wb__em">
                勾上之后会向学习通发出真实的观看记录请求。演练只把要发的地址算出来，不发。
              </em>
            </span>
          </label>
        </div>

        <p v-if="apply" class="wb__warn mono">
          目标：multimedia/log/a…（音视频）· ananas/job…（阅读/文档/图书）· zhibo saveTimePc（直播）
        </p>

        <!-- ---------- 动作 ---------- -->
        <div class="row wb__actions">
          <button
            type="button"
            class="btn"
            :class="apply && confirming ? 'btn--danger' : 'btn--primary'"
            :disabled="running"
            @click="start"
          >
            <template v-if="running">正在跑…</template>
            <template v-else-if="confirming">确认，真的发出去</template>
            <template v-else-if="apply">开始上报</template>
            <template v-else>演练一遍</template>
          </button>

          <button v-if="confirming" type="button" class="btn btn--ghost" @click="confirming = false">
            等等，我再看看
          </button>

          <button
            v-if="running"
            type="button"
            class="btn btn--danger"
            :disabled="task?.cancel_requested"
            @click="cancel"
          >
            {{ task?.cancel_requested ? '取消中…' : '取消' }}
          </button>
        </div>

        <!-- ---------- 跑起来了 ---------- -->
        <div v-if="task" class="wb__run">
          <div class="wb__runhead">
            <span class="pill" :class="statusPillClass">
              {{ task.state === 'cancelled' ? '已取消' : task.state === 'failed' ? '失败' : (apply ? '上报' : '演练') }}{{ mode === 'smart' ? ' · 智能' : mode === 'paced' ? ' · 真实心跳' : ' · 递进' }}{{ mode !== 'ramp' ? ` · ${speed}x` : '' }}{{ workers > 1 ? ` · ${workers} 并发` : '' }}
            </span>
            <span class="wb__msg">{{ task.cancel_requested && running ? '正在取消，等待当前步骤停下…' : (task.message || '正在准备…') }}</span>
          </div>
          <ProgressBar v-if="running" :ratio="task.progress" size="sm" />

          <div v-if="finished && task.state === 'done'" class="wb__result">
            <p class="wb__sum">
              {{ applied ? '已上报' : '演练通过' }}
              <strong>{{ counts.done ?? 0 }}</strong> 个任务点
              <template v-if="counts.total">／共 {{ counts.total }} 个</template>
              <template v-if="counts.failed">· 失败 {{ counts.failed }} 个</template>
              <template v-if="counts.skipped">· 跳过 {{ counts.skipped }} 个</template>
            </p>
            <p class="muted">发出 {{ counts.requests ?? 0 }} 次请求。</p>

            <ul v-if="targets.length" class="wb__list">
              <li v-for="(row, index) in targets" :key="index" class="wb__item">
                <span
                  class="pill"
                  :class="row.ok === true ? 'pill--ok' : row.ok === false ? 'pill--danger' : 'pill--neutral'"
                >
                  {{ row.ok === true ? '成功' : row.ok === false ? '失败' : '跳过' }}
                </span>
                <span class="wb__itemlabel">{{ row.label || '（没有名字）' }}</span>
                <span v-if="row.reason" class="wb__itemreason muted">{{ row.reason }}</span>
              </li>
            </ul>
          </div>

          <NoteBanner
            v-else-if="finished && task.state === 'failed'"
            tone="danger"
            title="上报失败"
            :body="task.error?.message || task.message || '没有更多信息'"
            :fix="task.error?.hint || ''"
          />

          <details v-if="logs.length" class="wb__logs">
            <summary class="muted">看日志（{{ logs.length }} 行）</summary>
            <pre class="mono wb__pre">{{ logs.map((line) => line.text).join('\n') }}</pre>
          </details>
        </div>

        <p class="wb__foot muted">
          演练与上报共用同一套签名和白名单，演练能算出来，上报才发得出去。
        </p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.wb {
  position: fixed;
  inset: 0;
  z-index: var(--z-modal);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--s-5);
}

.wb__backdrop {
  position: absolute;
  inset: 0;
  background: rgba(15, 23, 42, 0.55);
}

.wb__panel {
  position: relative;
  width: min(38rem, 100%);
  max-height: min(82vh, 100%);
  overflow-y: auto;
  box-shadow: var(--shadow-4);
}

.wb__body {
  display: flex;
  flex-direction: column;
  gap: var(--s-4);
}

.wb__group {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
  border: 0;
  padding: 0;
  margin: 0;
}

.wb__grid {
  display: grid;
  gap: var(--s-3);
  grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr));
}

.wb__check {
  display: flex;
  align-items: flex-start;
  gap: var(--s-2);
  font-size: var(--fs-sm);
  cursor: pointer;
}

.wb__check--danger {
  padding: var(--s-3);
  border: 1px solid var(--danger-border);
  border-radius: var(--r-md);
  background: var(--danger-soft);
}

.wb__em {
  display: block;
  margin-top: 2px;
  font-style: normal;
  color: var(--text-muted);
  font-size: var(--fs-xs);
}

.wb__write {
  border-top: 1px solid var(--border);
  padding-top: var(--s-3);
}

.wb__warn {
  margin: 0;
  font-size: var(--fs-xs);
  color: var(--danger);
}

.wb__actions {
  flex-wrap: wrap;
  gap: var(--s-2);
}

.wb__run {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  border-top: 1px solid var(--border);
  padding-top: var(--s-3);
}

.wb__runhead {
  display: flex;
  align-items: center;
  gap: var(--s-2);
  flex-wrap: wrap;
}

.wb__msg {
  font-size: var(--fs-sm);
  color: var(--text-muted);
}

.wb__result {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
}

.wb__sum {
  margin: 0;
  font-size: var(--fs-sm);
}

.wb__list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 15rem;
  overflow-y: auto;
}

.wb__item {
  display: flex;
  align-items: baseline;
  gap: var(--s-2);
  font-size: var(--fs-xs);
}

.wb__itemlabel {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.wb__itemreason {
  flex: 0 1 auto;
  max-width: 45%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.wb__logs summary {
  cursor: pointer;
  font-size: var(--fs-xs);
}

.wb__pre {
  margin: var(--s-2) 0 0;
  max-height: 12rem;
  overflow: auto;
  font-size: var(--fs-xs);
  white-space: pre-wrap;
  word-break: break-all;
}

.wb__foot {
  margin: 0;
  font-size: var(--fs-xs);
}
</style>
