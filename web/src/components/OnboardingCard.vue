<script setup lang="ts">
/**
 * 新用户引导：三步走完就能用。
 *
 * 这一页显示什么完全由真实状态推导（有没有账号、有没有数据、有没有待办），
 * 不是「点了下一步就打个勾」。所以它会自己往回退：把账号删了就重新亮起第一步。
 *
 * 关掉之后不再出现（存在浏览器本地），老用户不会被同一个面板烦第二次。
 */
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'

import { useAccountsStore } from '@/stores/accounts'
import { useDashboardStore } from '@/stores/dashboard'
import { useTasksStore } from '@/stores/tasks'

const STORAGE_KEY = 'studydash.onboarding.dismissed'

const accounts = useAccountsStore()
const dash = useDashboardStore()
const tasks = useTasksStore()
const router = useRouter()

function readDismissed(): boolean {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

const dismissed = ref(readDismissed())

const hasAccount = computed(() => accounts.enabled.length > 0)

const hasCourses = computed(() => dash.hasData && !dash.isDemo)

const hasTodo = computed(() => hasCourses.value && (dash.timeline.length > 0 || dash.courses.length > 0))

const fetching = computed(() => tasks.active.some((t) => t.kind === 'fetch'))

interface Step {
  key: string
  title: string
  body: string
  done: boolean
  action: string
}

const steps = computed<Step[]>(() => [
  {
    key: 'account',
    title: '绑定学习账号',
    body: '用手机扫一下二维码就行，密码不用交给这个工具。',
    done: hasAccount.value,
    action: '去绑定',
  },
  {
    key: 'fetch',
    title: '同步一次课程',
    body: '把你的课程、任务点、作业拉下来，大约十几秒。',
    done: hasCourses.value,
    action: fetching.value ? '正在同步…' : '开始同步',
  },
  {
    key: 'todo',
    title: '看待办和进度',
    body: '哪些快到期、哪些还没做，一眼能看完。',
    done: hasTodo.value,
    action: '去看待办',
  },
])

const doneCount = computed(() => steps.value.filter((s) => s.done).length)

/** 当前该做的那一步，只能有一个。全都做完了就是 -1。 */
const current = computed(() => steps.value.findIndex((s) => !s.done))

const visible = computed(() => !dismissed.value && doneCount.value < steps.value.length)

const percent = computed(() => Math.round((doneCount.value / steps.value.length) * 100))

function dismiss(): void {
  dismissed.value = true
  try {
    window.localStorage.setItem(STORAGE_KEY, '1')
  } catch {
    /* 存不了就算了，下次刷新还会出现，不影响使用 */
  }
}

async function act(index: number): Promise<void> {
  const step = steps.value[index]
  if (!step || step.done) return

  if (step.key === 'account') {
    await router.push('/accounts')
    return
  }
  if (step.key === 'fetch') {
    if (!hasAccount.value) {
      await router.push('/accounts')
      return
    }
    if (fetching.value) return
    await tasks.start('fetch', {})
    return
  }
  await router.push('/timeline')
}
</script>

<template>
  <section v-if="visible" class="onb card" aria-labelledby="onb-title">
    <header class="onb__head">
      <div>
        <h2 id="onb-title" class="onb__title">三步开始用</h2>
        <p class="onb__sub muted">做完下面三步，剩下的它自己会更新。</p>
      </div>
      <button type="button" class="btn btn--ghost btn--sm" @click="dismiss">以后不再提示</button>
    </header>

    <div class="onb__bar" role="progressbar" :aria-valuenow="doneCount" aria-valuemin="0"
      :aria-valuemax="steps.length" :aria-valuetext="`已完成 ${doneCount} / ${steps.length} 步`">
      <span class="onb__fill" :style="{ width: `${percent}%` }" />
    </div>

    <ol class="onb__steps">
      <li
        v-for="(step, i) in steps"
        :key="step.key"
        class="onb__step"
        :class="{ 'onb__step--done': step.done, 'onb__step--now': i === current }"
      >
        <span class="onb__num" aria-hidden="true">{{ step.done ? '✓' : i + 1 }}</span>
        <div class="onb__text">
          <p class="onb__name">{{ step.title }}</p>
          <p class="onb__body faint">{{ step.body }}</p>
        </div>
        <button
          v-if="!step.done"
          type="button"
          class="btn btn--sm"
          :class="i === current ? 'btn--primary' : ''"
          :disabled="step.key === 'fetch' && (fetching || !hasAccount)"
          @click="act(i)"
        >
          {{ step.action }}
        </button>
        <span v-else class="pill pill--ok">已完成</span>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.onb {
  display: flex;
  flex-direction: column;
  gap: var(--s-4);
  padding: var(--s-5);
}

.onb__head {
  display: flex;
  gap: var(--s-4);
  align-items: flex-start;
  justify-content: space-between;
}

.onb__title {
  font-size: var(--fs-lg);
}

.onb__sub {
  margin-top: 0.15rem;
  font-size: var(--fs-sm);
}

.onb__bar {
  height: 0.35rem;
  overflow: hidden;
  border-radius: var(--r-full);
  background: var(--surface-3);
}

.onb__fill {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, var(--accent), var(--accent-2));
  transition: width var(--dur-slow) var(--ease-out);
}

.onb__steps {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  margin: 0;
  padding: 0;
  list-style: none;
}

.onb__step {
  display: flex;
  gap: var(--s-3);
  align-items: center;
  padding: var(--s-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  transition:
    background var(--dur-fast) var(--ease),
    border-color var(--dur-fast) var(--ease);
}

.onb__step--now {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.onb__step--done {
  opacity: 0.72;
}

.onb__num {
  display: grid;
  flex: none;
  place-items: center;
  width: 1.65rem;
  height: 1.65rem;
  border-radius: var(--r-full);
  background: var(--surface-3);
  color: var(--text-muted);
  font-size: var(--fs-xs);
  font-weight: 700;
}

.onb__step--now .onb__num {
  background: var(--accent);
  color: #fff;
}

.onb__step--done .onb__num {
  background: var(--ok);
  color: #fff;
}

.onb__text {
  min-width: 0;
  flex: 1;
}

.onb__name {
  font-size: var(--fs-sm);
  font-weight: 600;
}

.onb__body {
  font-size: var(--fs-xs);
  line-height: 1.6;
}

@media (max-width: 640px) {
  .onb__step {
    flex-wrap: wrap;
  }
}
</style>
