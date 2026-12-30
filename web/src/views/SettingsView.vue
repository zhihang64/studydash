<script setup lang="ts">
/**
 * 设置与环境自检。
 *
 * 表单是「本地草稿 + 显式保存」而不是改一下就发请求：抓取参数一次要改好几个，
 * 每个击键都发一次 PATCH 既没必要也会让「到底存了没有」变得含糊。
 * 主题是例外——它得立刻生效，所以那个单独走即点即存。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { api } from '@/api/client'
import NoteBanner from '@/components/NoteBanner.vue'
import { toast } from '@/composables/useToast'
import { THEME_LABEL, setTheme, themeChoice, type ThemeChoice } from '@/composables/useTheme'
import { useSessionStore } from '@/stores/session'
import { useSettingsStore } from '@/stores/settings'
import { formatDuration } from '@/utils/format'

const settings = useSettingsStore()
const session = useSessionStore()

const timeout = ref(8)
const delay = ref(0.4)
const retries = ref(2)
const fetchWorkers = ref(1)
const userAgent = ref('')
const alertDays = ref(3)
const autoSyncMinutes = ref(0)
const keepRaw = ref(true)
// 题库：token 留空表示「不改」，只有真输了新 token 才算脏
const tikuToken = ref('')
const clearTikuToken = ref(false)
const tikuApi = ref('https://tk.enncy.cn/query')
const tikuCoverRate = ref(0.8)
// 大模型：key 同样留空表示「不改」
const llmBase = ref('')
const llmKey = ref('')
const clearLlmKey = ref(false)
const llmModel = ref('deepseek-chat')
const llmConf = ref(0.6)

interface LlmPreset {
  name: string
  base: string
  model: string
  hint: string
}

/** 这些都兼容 OpenAI 的 /chat/completions，注册完拿 Key 就能用。 */
const LLM_PRESETS: LlmPreset[] = [
  {
    name: 'DeepSeek',
    base: 'https://api.deepseek.com/v1',
    model: 'deepseek-chat',
    hint: '便宜、中文好，推荐先用这个',
  },
  {
    name: '通义千问',
    base: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    model: 'qwen-plus',
    hint: '阿里云百炼',
  },
  {
    name: 'Kimi',
    base: 'https://api.moonshot.cn/v1',
    model: 'moonshot-v1-8k',
    hint: '月之暗面',
  },
  {
    name: '智谱 GLM',
    base: 'https://open.bigmodel.cn/api/paas/v4',
    model: 'glm-4-flash',
    hint: '有免费额度',
  },
  {
    name: '本机 Ollama',
    base: 'http://127.0.0.1:11434/v1',
    model: 'qwen2.5:7b',
    hint: '不用 Key，但要先 ollama pull',
  },
]

const llmTesting = ref(false)
const llmTestMsg = ref('')
const llmTestOk = ref(false)

/** 拿一道口算题真实打一次接口：填完 key 最想知道的就是「通了没有」。 */
async function testLlm(): Promise<void> {
  llmTesting.value = true
  llmTestMsg.value = ''
  try {
    const result = await api.testLlm({
      base_url: llmBase.value.trim(),
      ...(llmKey.value.trim() ? { api_key: llmKey.value.trim() } : {}),
      model: llmModel.value.trim(),
    })
    llmTestOk.value = result.ok
    llmTestMsg.value = result.ok ? `${result.message}（${result.elapsed_ms} 毫秒）` : result.message
    if (result.ok) toast.ok('大模型连上了', '点保存，之后答题就会用它。')
    else toast.error('连不上', result.message)
  } catch (err) {
    llmTestOk.value = false
    llmTestMsg.value = err instanceof Error ? err.message : String(err)
    toast.error('连不上', llmTestMsg.value)
  } finally {
    llmTesting.value = false
  }
}

function usePreset(preset: LlmPreset): void {
  llmBase.value = preset.base
  llmModel.value = preset.model
  toast.info(`已填好 ${preset.name}`, '还要粘贴你的 API Key，然后点保存。')
}

const themes: ThemeChoice[] = ['auto', 'light', 'dark']

const dirty = computed(() => {
  const http = settings.http
  const tiku = settings.tiku
  const llm = settings.llm
  return (
    timeout.value !== http.timeout ||
    delay.value !== http.delay ||
    retries.value !== http.retries ||
    fetchWorkers.value !== http.fetch_workers ||
    userAgent.value !== http.user_agent ||
    tikuToken.value.trim() !== '' ||
    clearTikuToken.value ||
    tikuApi.value !== tiku.api ||
    tikuCoverRate.value !== tiku.cover_rate ||
    llmBase.value !== llm.base_url ||
    llmModel.value !== llm.model ||
    llmConf.value !== llm.min_confidence ||
    llmKey.value.trim() !== '' ||
    clearLlmKey.value ||
    alertDays.value !== settings.alertDays ||
    autoSyncMinutes.value !== settings.autoSyncMinutes ||
    keepRaw.value !== (settings.view?.keep_raw ?? true)
  )
})

function syncFromStore(): void {
  const http = settings.http
  const tiku = settings.tiku
  const llm = settings.llm
  timeout.value = http.timeout
  delay.value = http.delay
  retries.value = http.retries
  fetchWorkers.value = http.fetch_workers ?? 1
  userAgent.value = http.user_agent
  tikuToken.value = ''
  clearTikuToken.value = false
  tikuApi.value = tiku.api
  tikuCoverRate.value = tiku.cover_rate
  llmBase.value = llm.base_url
  llmKey.value = ''
  clearLlmKey.value = false
  llmModel.value = llm.model
  llmConf.value = llm.min_confidence
  alertDays.value = settings.alertDays
  autoSyncMinutes.value = settings.autoSyncMinutes
  keepRaw.value = settings.view?.keep_raw ?? true
}

watch(() => settings.view, syncFromStore, { immediate: true })

async function pickTheme(value: ThemeChoice): Promise<void> {
  setTheme(value)
  const ok = await settings.save({ ui: { theme: value } })
  if (!ok) toast.warn('主题没能存到配置文件', '这次会话仍然生效，但重启后会回到原来的设置。')
}

async function saveAll(): Promise<void> {
  const token = tikuToken.value.trim()
  const ok = await settings.save({
    http: {
      timeout: Number(timeout.value),
      delay: Number(delay.value),
      retries: Number(retries.value),
      fetch_workers: Number(fetchWorkers.value),
      user_agent: userAgent.value.trim(),
    },
    // token 留空 = 保持服务端已存的那个；勾选清除则显式发空串清掉
    tiku: {
      api: tikuApi.value.trim(),
      cover_rate: Number(tikuCoverRate.value),
      ...(token ? { token } : clearTikuToken.value ? { token: '' } : {}),
    },
    // key 留空 = 保持服务端已存的那个；勾选清除则显式发空串清掉
    llm: {
      base_url: llmBase.value.trim(),
      model: llmModel.value.trim() || 'deepseek-chat',
      min_confidence: Number(llmConf.value),
      ...(llmKey.value.trim() ? { api_key: llmKey.value.trim() } : clearLlmKey.value ? { api_key: '' } : {}),
    },
    ui: {
      theme: themeChoice.value,
      alert_days: Number(alertDays.value),
      auto_sync_minutes: Number(autoSyncMinutes.value),
    },
    keep_raw: keepRaw.value,
  })
  if (ok) {
    tikuToken.value = ''
    clearTikuToken.value = false
    llmKey.value = ''
    clearLlmKey.value = false
    toast.ok('设置已保存', '下次抓取就会用新的参数。')
  } else toast.error('保存失败', settings.error)
}

function revert(): void {
  syncFromStore()
}

async function runDoctor(): Promise<void> {
  await settings.runDoctor()
  const failed = settings.failedChecks.length
  if (failed) toast.warn(`有 ${failed} 项没通过`, '看下面的清单，每一条都给了怎么修。')
  else toast.ok('自检通过', '环境看起来没问题。')
}

let healthTimer = 0

onMounted(() => {
  void settings.load()
  void session.load()
  void session.refreshHealth()
  void settings.runDoctor()
  healthTimer = window.setInterval(() => {
    void session.refreshHealth()
  }, 30_000)
})

onBeforeUnmount(() => {
  window.clearInterval(healthTimer)
})
</script>

<template>
  <div class="stack">
    <header class="head">
      <div>
        <h1>设置</h1>
        <p class="muted">这些改动写进配置文件，命令行版和网页版共用同一份。</p>
      </div>
    </header>

    <!-- ------------------------------ 外观 ------------------------------ -->

    <section class="card" aria-labelledby="theme-title">
      <header class="card__head">
        <h2 id="theme-title" class="card__title">
          外观
          <span class="card__hint">这一项点一下立刻生效</span>
        </h2>
      </header>

      <div class="themes" role="radiogroup" aria-labelledby="theme-title">
        <button
          v-for="item in themes"
          :key="item"
          type="button"
          role="radio"
          class="theme"
          :class="{ 'theme--on': themeChoice === item }"
          :aria-checked="themeChoice === item"
          @click="pickTheme(item)"
        >
          <span class="theme__mark" aria-hidden="true">{{ item === 'auto' ? '◐' : item === 'light' ? '☀' : '☾' }}</span>
          <span class="theme__name">{{ THEME_LABEL[item] }}</span>
          <span class="theme__hint faint">
            {{ item === 'auto' ? '跟着系统走' : item === 'light' ? '始终浅色' : '始终深色' }}
          </span>
        </button>
      </div>
    </section>

    <!-- ------------------------------ 抓取参数 ------------------------------ -->

    <section class="card" aria-labelledby="http-title">
      <header class="card__head">
        <h2 id="http-title" class="card__title">
          抓取参数
          <span class="card__hint">温和一点不容易被平台当成异常流量</span>
        </h2>
      </header>

      <div class="form">
        <div class="field">
          <label class="label" for="set-alert">提前几天提醒</label>
          <input id="set-alert" v-model.number="alertDays" class="input" type="number" min="0" max="30" step="1" />
          <p class="help">作业离截止还有几天时开始标红。默认 3 天。</p>
        </div>

        <div class="field">
          <label class="label" for="set-autosync">后台定时自动同步</label>
          <select id="set-autosync" v-model.number="autoSyncMinutes" class="select">
            <option :value="0">关闭（仅手动同步）</option>
            <option :value="15">每 15 分钟</option>
            <option :value="30">每 30 分钟</option>
            <option :value="60">每 1 小时</option>
            <option :value="180">每 3 小时</option>
          </select>
          <p class="help">服务挂在后台时自动拉取最新作业与进度，打开页面不用等手动点同步。</p>
        </div>
      </div>

      <!-- 这些参数只有在「同步总失败」或「想更快」时才需要动，先收起来。 -->
      <details class="adv">
        <summary class="adv__head">
          高级选项
          <span class="adv__hint">一般不用动。同步失败或者嫌慢的时候再点开</span>
        </summary>

        <div class="form">
          <div class="field">
            <label class="label" for="set-timeout">请求超时（秒）</label>
            <input id="set-timeout" v-model.number="timeout" class="input" type="number" min="1" max="120" step="1" />
            <p class="help">单个请求最多等多久。网络慢就调大，默认 8 秒。</p>
          </div>

          <div class="field">
            <label class="label" for="set-delay">请求间隔（秒）</label>
            <input id="set-delay" v-model.number="delay" class="input" type="number" min="0" max="10" step="0.1" />
            <p class="help">每次请求之间歇一下。0 表示不限速；同步一个账号建议留 0.4 秒以上。</p>
          </div>

          <div class="field">
            <label class="label" for="set-retries">失败重试次数</label>
            <input id="set-retries" v-model.number="retries" class="input" type="number" min="0" max="6" step="1" />
            <p class="help">只对超时和服务端错误重试；4xx 一次就放弃，免得白敲。</p>
          </div>

          <div class="field">
            <label class="label" for="set-workers">同步并发数</label>
            <input
              id="set-workers"
              v-model.number="fetchWorkers"
              class="input"
              type="number"
              min="1"
              max="8"
              step="1"
            />
            <p class="help">
              同时抓几路。1 是老实排队；调到 4 能快两三倍，代价是请求更密集、更容易被平台限速。
            </p>
          </div>

          <div class="field field--wide">
            <label class="label" for="set-ua">User-Agent</label>
            <input id="set-ua" v-model="userAgent" class="input mono" type="text" spellcheck="false" />
            <p class="help">
              留空就用内置的 Chrome UA。改成别的通常只会让平台多一层怀疑，不建议动。
            </p>
          </div>
        </div>
      </details>

      <div class="row actions">
        <button type="button" class="btn btn--primary" :disabled="!dirty || settings.saving" @click="saveAll">
          {{ settings.saving ? '保存中…' : '保存设置' }}
        </button>
        <button type="button" class="btn" :disabled="!dirty" @click="revert">放弃改动</button>
        <span v-if="dirty" class="pill pill--warn">有未保存的改动</span>
      </div>
    </section>

    <!-- ------------------------------ 大模型答题 ------------------------------ -->

    <section class="card" aria-labelledby="llm-title">
      <header class="card__head">
        <h2 id="llm-title" class="card__title">
          大模型答题
          <span class="card__hint">章节测验自动作答：直接问模型，不依赖题库</span>
        </h2>
        <span v-if="settings.llm.enabled" class="pill pill--ok">已启用</span>
        <span v-else class="pill pill--neutral">没配置</span>
      </header>

      <div class="presets">
        <span class="label">常用服务（点一下自动填好地址和模型名）</span>
        <div class="presets__row">
          <button
            v-for="preset in LLM_PRESETS"
            :key="preset.name"
            type="button"
            class="btn btn--sm"
            :title="preset.hint"
            @click="usePreset(preset)"
          >
            {{ preset.name }}
          </button>
        </div>
        <p class="help">
          这些服务都用同一套 OpenAI 接口。注册 → 建一个 API Key → 粘到下面 → 保存，就能用。
        </p>
      </div>

      <div class="form">
        <div class="field field--wide">
          <label class="label" for="set-llm-base">接口地址</label>
          <input
            id="set-llm-base"
            v-model="llmBase"
            class="input mono"
            type="url"
            spellcheck="false"
            placeholder="https://api.deepseek.com/v1"
          />
          <p class="help">
            填到 <code>…/v1</code> 为止，别把 <code>/chat/completions</code> 也贴进来。留空就关掉这个
            功能，不影响其它东西。
          </p>
        </div>

        <div class="field field--wide">
          <div class="row">
            <label class="label" for="set-llm-key">API Key</label>
            <button
              v-if="settings.llm.key_set && !clearLlmKey"
              type="button"
              class="btn btn--ghost btn--sm"
              @click="clearLlmKey = true; llmKey = ''"
            >
              清除已保存的 Key
            </button>
            <span v-else-if="clearLlmKey" class="pill pill--warn">保存后将清除已存 Key</span>
          </div>
          <input
            id="set-llm-key"
            v-model="llmKey"
            class="input mono"
            type="password"
            autocomplete="off"
            spellcheck="false"
            :placeholder="
              clearLlmKey
                ? '保存后将清空已存 Key（重新输入可覆盖）'
                : settings.llm.key_set
                  ? `${settings.llm.api_key}，留空不改`
                  : '粘贴服务商给你的 Key'
            "
            @input="clearLlmKey = llmKey.trim() ? false : clearLlmKey"
          />
          <p class="help">只存在本机配置文件里，回读时打码。本机 Ollama 可以空着不填。</p>
        </div>

        <div class="field">
          <label class="label" for="set-llm-model">模型名</label>
          <input
            id="set-llm-model"
            v-model="llmModel"
            class="input mono"
            spellcheck="false"
            placeholder="deepseek-chat"
          />
          <p class="help">照抄服务商文档里的型号名即可。</p>
        </div>

        <div class="field">
          <label class="label" for="set-llm-conf">把握低于这个值就空着</label>
          <input
            id="set-llm-conf"
            v-model.number="llmConf"
            class="input"
            type="number"
            min="0"
            max="1"
            step="0.05"
          />
          <p class="help">模型自报的把握低于这个值，这题就不填。宁可漏答，也别猜错。</p>
        </div>
      </div>

      <div class="row actions">
        <button
          type="button"
          class="btn btn--primary"
          :disabled="!dirty || settings.saving"
          @click="saveAll"
        >
          {{ settings.saving ? '保存中…' : '保存设置' }}
        </button>
        <button
          type="button"
          class="btn"
          :disabled="llmTesting || !llmBase.trim()"
          @click="testLlm"
        >
          {{ llmTesting ? '测试中…' : '测试连接' }}
        </button>
        <button type="button" class="btn" :disabled="!dirty" @click="revert">放弃改动</button>
        <span class="faint">保存后会在下一次答题时生效</span>
      </div>
      <p v-if="llmTestMsg" class="llm-test" :class="llmTestOk ? 'llm-test--ok' : 'llm-test--bad'">
        {{ llmTestMsg }}
      </p>
    </section>

    <!-- ------------------------------ 题库 ------------------------------ -->

    <section class="card" aria-labelledby="tiku-title">
      <header class="card__head">
        <h2 id="tiku-title" class="card__title">
          题库（备用）
          <span class="card__hint">没有大模型 Key 时才用；配了大模型就不必管这里</span>
        </h2>
      </header>

      <div class="form">
        <div class="field field--wide">
          <div class="row">
            <label class="label" for="set-tiku-token">题库 token</label>
            <button
              v-if="settings.tiku.token_set && !clearTikuToken"
              type="button"
              class="btn btn--ghost btn--sm"
              @click="clearTikuToken = true; tikuToken = ''"
            >
              清除已保存的 token
            </button>
            <span v-else-if="clearTikuToken" class="pill pill--warn">保存后将清除已存 token</span>
          </div>
          <input
            id="set-tiku-token"
            v-model="tikuToken"
            class="input mono"
            type="password"
            autocomplete="off"
            spellcheck="false"
            :placeholder="
              clearTikuToken
                ? '保存后将清空已存 token（重新输入可覆盖）'
                : settings.tiku.token_set
                  ? `${settings.tiku.token}，留空不改`
                  : '未配置'
            "
            @input="clearTikuToken = tikuToken.trim() ? false : clearTikuToken"
          />
          <p class="help">
            题库服务里查到的那串 token。保存在本机配置文件里，接口回读时是打码的；留空表示不改。
          </p>
        </div>

        <div class="field field--wide">
          <label class="label" for="set-tiku-api">题库接口</label>
          <input
            id="set-tiku-api"
            v-model="tikuApi"
            class="input mono"
            type="url"
            spellcheck="false"
          />
          <p class="help">默认言溪题库。换别家只要接口兼容「问题进、答案出」就能用。</p>
        </div>

        <div class="field">
          <label class="label" for="set-tiku-cover">最低覆盖率</label>
          <input
            id="set-tiku-cover"
            v-model.number="tikuCoverRate"
            class="input"
            type="number"
            min="0"
            max="1"
            step="0.05"
          />
          <p class="help">
            题库答上来的比例低于这个值就只保存、不交卷。默认 0.8 —— 硬交低分卷子会把这个测验记
            成低分，比不交更糟。
          </p>
        </div>
      </div>

      <div class="row actions">
        <button type="button" class="btn btn--primary" :disabled="!dirty || settings.saving" @click="saveAll">
          {{ settings.saving ? '保存中…' : '保存设置' }}
        </button>
        <button type="button" class="btn" :disabled="!dirty" @click="revert">放弃改动</button>
      </div>
    </section>

    <!-- ------------------------------ 数据 ------------------------------ -->

    <section class="card" aria-labelledby="data-title">
      <header class="card__head">
        <h2 id="data-title" class="card__title">数据</h2>
      </header>

      <label class="check">
        <input v-model="keepRaw" type="checkbox" />
        <span>
          保留探测到的原始响应
          <span class="faint">（写在 data/raw/，方便平台改版时对齐字段；里面可能含课程名，分享前留意）</span>
        </span>
      </label>

      <dl class="facts">
        <div>
          <dt>工作目录</dt>
          <dd class="mono">{{ settings.home || '—' }}</dd>
        </div>
        <div>
          <dt>配置文件</dt>
          <dd class="mono">{{ settings.configPath || '—' }}</dd>
        </div>
      </dl>

      <div v-if="dirty" class="row actions">
        <button type="button" class="btn btn--primary" :disabled="settings.saving" @click="saveAll">
          {{ settings.saving ? '保存中…' : '保存设置' }}
        </button>
        <button type="button" class="btn" @click="revert">放弃改动</button>
        <span class="pill pill--warn">有未保存的改动</span>
      </div>
    </section>

    <!-- ------------------------------ 自检 ------------------------------ -->

    <section class="card" aria-labelledby="doctor-title">
      <header class="card__head">
        <h2 id="doctor-title" class="card__title">
          环境自检
          <span class="card__hint">只有「×」才算真出问题，「!」是提醒</span>
        </h2>
        <button type="button" class="btn btn--sm" :disabled="settings.checking" @click="runDoctor">
          {{ settings.checking ? '检查中…' : '重新检查' }}
        </button>
      </header>

      <NoteBanner
        v-if="settings.checks.length && !settings.healthy"
        tone="danger"
        :title="`有 ${settings.failedChecks.length} 项没通过`"
        :body="settings.failedChecks.map((c) => c.name).join('、')"
      />

      <ul class="checks">
        <li v-for="item in settings.checks" :key="item.name" class="check-row" :class="`check-row--${item.level}`">
          <span class="check-row__mark" aria-hidden="true">
            {{ item.level === 'ok' ? '✓' : item.level === 'warn' ? '!' : '×' }}
          </span>
          <div class="check-row__body">
            <p class="check-row__name">{{ item.name }}</p>
            <p class="check-row__detail">{{ item.detail }}</p>
            <p v-if="item.fix && item.level !== 'ok'" class="check-row__fix">{{ item.fix }}</p>
          </div>
        </li>
      </ul>

      <p v-if="!settings.checks.length" class="faint">还没跑过自检。</p>
    </section>

    <!-- ------------------------------ 关于 ------------------------------ -->

    <section class="card" aria-labelledby="about-title">
      <header class="card__head">
        <h2 id="about-title" class="card__title">关于</h2>
      </header>

      <dl class="facts">
        <div>
          <dt>版本</dt>
          <dd class="mono">studydash {{ session.version || session.bootVersion || '—' }}</dd>
        </div>
        <div>
          <dt>数据格式版本</dt>
          <dd class="mono">payload schema v{{ session.schema || '—' }}</dd>
        </div>
        <div>
          <dt>运行环境</dt>
          <dd class="mono">{{ session.python || '—' }} · {{ session.platform || '—' }}</dd>
        </div>
        <div>
          <dt>分发方式</dt>
          <dd>{{ session.frozen ? '打包版（exe）' : '源码 / pip 安装' }}</dd>
        </div>
        <div>
          <dt>本次已运行</dt>
          <dd>{{ formatDuration(session.uptimeS) }}</dd>
        </div>
      </dl>

      <NoteBanner
        tone="info"
        title="默认只读，写操作隔离且需二次确认"
        body="日常同步、看板展示和导出全部走只读网络层，不发写请求；超星的任务点上报、章节测验答题与刷学习次数单独隔离，必须手动二次确认才会发出。"
      />
    </section>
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

.themes {
  display: grid;
  gap: var(--s-3);
  grid-template-columns: repeat(auto-fit, minmax(9rem, 1fr));
}

.theme {
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
  align-items: flex-start;
  padding: var(--s-3) var(--s-4);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface-2);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--dur-fast) var(--ease),
    background var(--dur-fast) var(--ease);
}

.theme:hover {
  border-color: var(--border-strong);
  background: var(--surface);
}

.theme--on {
  border-color: var(--accent-border);
  background: var(--accent-soft);
  box-shadow: inset 0 0 0 1px var(--accent-border);
}

.theme__mark {
  font-size: 1.15rem;
}

.theme--on .theme__mark {
  color: var(--accent);
}

.theme__name {
  font-weight: 600;
}

.theme__hint {
  font-size: var(--fs-xs);
}

.form {
  display: grid;
  gap: var(--s-4);
  grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr));
}

.field--wide {
  grid-column: 1 / -1;
}

.actions {
  margin-top: var(--s-4);
  padding-top: var(--s-4);
  border-top: 1px solid var(--border-subtle);
}

.check {
  display: flex;
  gap: var(--s-2);
  align-items: flex-start;
  font-size: var(--fs-md);
  cursor: pointer;
}

.check input {
  margin-top: 0.3rem;
  flex: none;
}

.facts {
  display: grid;
  gap: var(--s-3);
  margin: var(--s-4) 0 0;
  grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
}

.facts > div {
  padding: var(--s-3);
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-sm);
  background: var(--surface-2);
}

.facts dt {
  color: var(--text-faint);
  font-size: var(--fs-xs);
  font-weight: 600;
}

.facts dd {
  margin: var(--s-1) 0 0;
  overflow-wrap: anywhere;
  font-size: var(--fs-sm);
}

.checks {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
  margin: 0;
  padding: 0;
  list-style: none;
}

.check-row {
  display: flex;
  gap: var(--s-3);
  padding: var(--s-3);
  border: 1px solid var(--border-subtle);
  border-left: 3px solid var(--ok);
  border-radius: var(--r-sm);
  background: var(--surface-2);
}

.check-row--warn {
  border-left-color: var(--warn);
}

.check-row--fail {
  border-left-color: var(--danger);
}

.check-row__mark {
  flex: none;
  width: 1rem;
  color: var(--ok);
  font-weight: 700;
}

.check-row--warn .check-row__mark {
  color: var(--warn);
}

.check-row--fail .check-row__mark {
  color: var(--danger);
}

.check-row__body {
  min-width: 0;
}

.check-row__name {
  font-weight: 600;
}

.check-row__detail {
  margin-top: var(--s-1);
  color: var(--text-muted);
  font-size: var(--fs-sm);
  overflow-wrap: anywhere;
}

.check-row__fix {
  margin-top: var(--s-1);
  color: var(--text-faint);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  overflow-wrap: anywhere;
}
.presets {
  margin-bottom: var(--s-3);
}

.presets__row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--s-2);
  margin: var(--s-2) 0 0;
}

.llm-test {
  margin: var(--s-2) 0 0;
  font-size: var(--fs-sm);
}

.llm-test--ok {
  color: var(--ok);
}

.llm-test--bad {
  color: var(--danger);
}
</style>
