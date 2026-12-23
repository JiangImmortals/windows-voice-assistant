<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps({ api: Function, action: Function, busy: Boolean, historyShortcut: Number, session: String })
const bindings = ref({})
const sessions = ref(null)
const connections = ref([])
const agent = ref('Codex')
const id = ref('')
const page = ref('bindings')
const records = ref([])
const statusResult = ref(null)
const binding = computed(() => bindings.value[agent.value])
const savedSessionOutsideList = computed(() => binding.value && !sessions.value?.some(row => row.id === binding.value.id))
const labels = { queued: '排队发送', preparing: '连接中', submitting: '等目标确认', running: '已发送 · 执行中', waiting: '等待确认',
  waiting_for_task: '等待任务说明', completed: '本轮结束', failed: 'Agent 报告失败', blocked: '受权限限制',
  interrupted: '已中断', retained: '未发送 · 原话已保留', unconfirmed: '待核实', inserted: '已写入文本框',
  reading: '读取中', read: '已读取会话', read_failed: '读取失败' }
let timer
const scoped = path => path + '?session=' + encodeURIComponent(props.session)

function selectAgent(value) {
  agent.value = value
  statusResult.value = null
  sessions.value = null
  id.value = bindings.value[value]?.id || ''
}
function loadSessions() {
  props.action(async () => { sessions.value = await props.api('/agent-bindings/' + agent.value + '/sessions') })
}
function readBoundCodex() {
  statusResult.value = null
  props.action(async () => { statusResult.value = await props.api(scoped('/agent-bindings/codex/status'), 'POST') })
}
function save(method) {
  props.action(async () => {
    bindings.value = await props.api(scoped('/agent-bindings/' + agent.value), method,
      method === 'PUT' ? { id: id.value } : undefined)
    selectAgent(agent.value)
  })
}
async function loadRecords() { records.value = await props.api(scoped('/dictations')) }
function showRecords() {
  page.value = 'history'
  props.action(loadRecords)
}
onMounted(() => {
  props.action(async () => {
    const [saved, available] = await Promise.all([props.api(scoped('/agent-bindings')), props.api('/agent-connections')])
    bindings.value = saved
    connections.value = available
    selectAgent(Object.keys(saved)[0] || available.find(item => item.available)?.agent || 'Codex')
    if (props.historyShortcut) { page.value = 'history'; await loadRecords() }
  })
  timer = setInterval(() => { if (page.value === 'history' && !props.busy) loadRecords().catch(() => {}) }, 1800)
})
watch(() => props.historyShortcut, value => { if (value) showRecords() })
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <section>
    <div class="item-actions" aria-label="语音派活页面">
      <button class="outline" :aria-pressed="page === 'bindings'" :disabled="busy" @click="page = 'bindings'">绑定会话</button>
      <button class="outline" :aria-pressed="page === 'history'" :disabled="busy" @click="showRecords">语音输入记录</button>
    </div>
    <form v-if="page === 'bindings'" class="settings-details agent-form" @submit.prevent="save('PUT')">
      <p class="field-hint">选择已经存在的 Agent 会话。开始交谈后，可用这条对话的助理名称呼叫它。</p>
      <label>Agent
        <select aria-label="Agent" :value="agent" :disabled="busy" @change="selectAgent($event.target.value)">
          <option v-for="connection in connections" :key="connection.agent" :value="connection.agent" :disabled="!connection.available">
            {{ connection.agent }}{{ connection.available ? '' : ' · 待接入会话列表' }}
          </option>
        </select>
      </label>
      <div v-for="[kind, target] in Object.entries(bindings)" :key="kind" class="bound-session">
        <span class="field-hint">当前绑定 · {{ kind }}</span>
        <strong>{{ target.name || target.id }}</strong>
        <span v-if="target.cwd" class="field-hint">{{ target.cwd }}</span>
      </div>
      <p v-if="!Object.keys(bindings).length" class="field-hint">尚未绑定会话</p>
      <p v-if="binding && !binding.connection" class="field-hint">请从会话列表重新选择一次，确认当前连接。</p>
      <template v-if="connections.some(item => item.agent === agent && item.available)">
        <div class="item-actions">
          <button type="button" class="outline" :disabled="busy" @click="loadSessions">列出 {{ agent }} 会话</button>
          <button v-if="binding && agent === 'Codex'" type="button" class="outline" :disabled="busy" @click="readBoundCodex">读取已绑定会话</button>
        </div>
        <p v-if="statusResult" :class="statusResult.status === 'read_failed' ? 'error' : 'field-hint'" role="status">
          {{ statusResult.summary }}
        </p>
        <label>已有会话
          <select v-model="id" :disabled="busy || !sessions?.length">
            <option value="">{{ sessions?.length ? '请选择会话' : '点击上方按钮加载会话列表' }}</option>
            <option v-if="savedSessionOutsideList" :value="binding.id">{{ binding.name || binding.id }} · 当前绑定</option>
            <option v-for="row in sessions" :key="row.id" :value="row.id">{{ row.name || row.id }} · {{ row.cwd }}</option>
          </select>
        </label>
      </template>
      <div class="item-actions">
        <button class="primary" :disabled="busy || !sessions?.some(row => row.id === id)">保存绑定</button>
        <button v-if="binding" type="button" class="outline" :disabled="busy" @click="save('DELETE')">解除绑定</button>
      </div>
    </form>
    <ul v-else class="setting-items" aria-label="语音输入记录">
      <li v-for="row in records" :key="row.id">
        <p><strong>{{ row.agent || row.target }}</strong> · {{ labels[row.status] || row.status }} · {{ new Date(row.created_at).toLocaleString('zh-CN') }}</p>
        <p v-if="row.conversation" class="field-hint">会话 {{ row.conversation }}</p>
        <p>{{ row.transcript }}</p>
        <p v-if="row.summary || row.detail" class="field-hint">{{ row.summary || row.detail }}</p>
      </li>
      <li v-if="!records.length" class="field-hint">还没有语音输入记录。</li>
    </ul>
  </section>
</template>
