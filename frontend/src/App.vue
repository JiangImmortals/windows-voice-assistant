<script setup>
import ExtensionSettings from './ExtensionSettings.vue'
import ContextSettings from './ContextSettings.vue'
import VoiceprintEnrollment from './VoiceprintEnrollment.vue'
import AgentSettings from './AgentSettings.vue'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'

const state = ref({ sessions: [], active: null, status: 'idle' })
const messages = ref([])
const draftInput = ref(null)
const drafts = reactive({})
const draft = computed({
  get: () => drafts[state.value.active] ?? state.value.correction?.text ?? '',
  set: value => { if (state.value.active) drafts[state.value.active] = value },
})
const compactWindow = window.matchMedia('(max-width: 720px)')
const compact = ref(compactWindow.matches)
const desktopHistory = ref(localStorage.getItem('voice-assistant-history') !== 'collapsed')
const historyDrawer = ref(false)
const historyOpen = computed(() => compact.value ? historyDrawer.value : desktopHistory.value)
const historyToggle = ref(null)
const settings = ref(null)
const savedVoice = ref(null)
const model = ref(null)
const synthesisNotes = {
  paddlespeech: '当前基线，可用来对比其他音色。',
  piper: '轻量普通话，适合比较短句开口速度和字音。',
  kokoro: '适合比较中英混读和快档语速。',
  moss: '适合比较自然度，建议先用短句试听。',
  melo: '用于比较普通话清晰度和中英混读。',
  zipvoice: '使用随模型发布的固定参考音色，适合比较自然度。',
}
const recognitionNotes = {
  'paraformer-int8': '适合比较普通话、数字和停顿句的最终转写。',
  'dolphin-int8': '适合比较口语、方言和中英混读的最终转写。',
}
function voiceModelGroups(choices, candidates) {
  const entries = Object.entries(choices)
  return [
    { label: '本轮新候选', entries: entries.filter(([key]) => candidates.includes(key)) },
    { label: '已有模型与基准', entries: entries.filter(([key]) => !candidates.includes(key)) },
  ].filter(group => group.entries.length)
}
const settingDataPages = ['model', 'recognition', 'playback', 'devices', 'speakers']
const assistantDraft = ref('')
const sessionDraft = ref(null)
const profileSessionId = ref(null)
const loadingSessionDetails = ref(false)
const profileSection = ref('session')
const assistantName = computed(() => state.value.assistant_name || '语音助手')
const dialog = ref(null)
const newDialog = ref(null)
const newName = ref('')
const newError = ref('')
const page = ref('')
const settingsBody = ref(null)
const settingsTitle = ref(null)
const extension = ref(null)
const previewing = ref(false)
const choosingSpeakerClips = ref(false)
const agentHistoryShortcut = ref(0)
const settingGroups = [
  { label: '模型', entries: [
    { id: 'recognition', title: '语音转文本', description: '听写模型与精度' },
    { id: 'playback', title: '文本转语音', description: '播报模型、音色和试听' },
    { id: 'model', title: '大模型处理', description: '普通聊天使用的模型与连接' },
  ] },
  { label: '声音', entries: [
    { id: 'devices', title: '音频设备', description: '麦克风和扬声器' },
    { id: 'speakers', title: '声纹', description: '说话人名称与录入样本' },
  ] },
  { label: '助理', entries: [
    { id: 'profile', title: '会话与助理', description: '对话名称、备注、助理名称与语音派活' },
    { id: 'prompt', title: '系统提示词', description: '设置下一轮使用的指令' },
    { id: 'memory', title: '记忆', description: '会话摘要与跨会话记忆' },
  ] },
  { label: '扩展', entries: [
    { id: 'skills', title: 'Skill', description: '编辑 SKILL.md' },
    { id: 'mcp', title: 'MCP', description: '编辑连接配置与测试工具' },
  ] },
]
const settingTitle = computed(() => settingGroups.flatMap(group => group.entries).find(entry => entry.id === page.value)?.title || '设置')
watch(page, async (next, previous) => {
  await nextTick()
  if (settingsBody.value) settingsBody.value.scrollTop = 0
  if (next) settingsTitle.value?.focus()
  else if (previous) settingsBody.value?.querySelector('[data-page="' + previous + '"]')?.focus()
})
const scrollPane = ref(null)
const busy = ref(false)
const notice = ref('')
const noticeError = ref(false)
const speakerBeingEdited = ref(null)
const voicePaused = computed(() => state.value.status === 'paused')
const connectedVoice = computed(() => state.value.status !== 'idle' && !voicePaused.value)
const voiceButton = computed(() => {
  if (state.value.agent_mode) return { label: '停止 Agent 对接', path: '/stop' }
  if (state.value.dispatch_target) return { label: '连接 ' + state.value.dispatch_target.agent, path: '/start?direct_agent=true' }
  return connectedVoice.value || voicePaused.value ? { label: '停止交谈', path: '/stop' } : { label: '开始交谈', path: '/start' }
})
const ordinaryVoiceActive = computed(() => !state.value.agent_mode && (connectedVoice.value || voicePaused.value))
const active = computed(() => state.value.sessions.find(row => row.id === state.value.active))
const phase = { idle: '麦克风已关闭', paused: '语音已暂停', connecting: '正在加载语音', listening: '正在听',
  thinking: '正在回复', speaking: '正在播报' }
const chosenVoice = computed(() => settings.value?.ttsChoices[settings.value?.settings.tts])
const date = value => new Date(value).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
let timer
let polling = false
let settingsNavigation = 0

async function api(path, method = 'GET', body) {
  const response = await fetch('/api' + path, { method,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '操作失败，请检查输入。')
  return data
}
async function refresh() {
  if (polling) return
  polling = true
  try {
    const next = await api('/state')
    const rows = next.active ? await api('/sessions/' + next.active) : []
    const pane = scrollPane.value
    const follow = next.active !== state.value.active || !pane || pane.scrollHeight - pane.scrollTop - pane.clientHeight < 110
    state.value = next
    messages.value = rows
    if (follow) {
      await nextTick()
      scrollPane.value?.scrollTo({ top: scrollPane.value.scrollHeight })
    }
  } catch (error) { if (!busy.value) notice.value = error.message }
  finally { polling = false }
}
async function action(fn) {
  if (busy.value) return
  busy.value = true
  notice.value = ''
  noticeError.value = false
  try { await fn() }
  catch (error) { notice.value = error.message; noticeError.value = true }
  finally { await refresh(); busy.value = false }
}
const post = path => action(() => api(path, 'POST'))
function resizeHistory(event) {
  compact.value = event.matches
  historyDrawer.value = false
}
function toggleHistory() {
  if (compact.value) historyDrawer.value = !historyDrawer.value
  else {
    desktopHistory.value = !desktopHistory.value
    localStorage.setItem('voice-assistant-history', desktopHistory.value ? 'expanded' : 'collapsed')
  }
}
function closeHistoryDrawer() {
  if (!compact.value || !historyDrawer.value) return
  historyDrawer.value = false
  historyToggle.value?.focus()
}
function selectChat(path) {
  closeHistoryDrawer()
  post(path)
}
function openNewChat() {
  closeHistoryDrawer()
  newName.value = ''
  newError.value = ''
  newDialog.value.showModal()
}
function createNamedChat() {
  action(async () => {
    newError.value = ''
    try {
      await api('/sessions', 'POST', { name: newName.value })
      newDialog.value.close()
    } catch (error) { newError.value = error.message }
  })
}
const refreshSettings = async () => {
  settings.value = await api('/settings')
  const config = settings.value.settings
  if (!config.tts_voice) config.tts_voice = settings.value.ttsChoices[config.tts]?.voices[0] ?? ''
  savedVoice.value = { ...config }
}
async function navigateSettings(next, row = active.value, section = 'session') {
  if (busy.value || (extension.value && !extension.value.confirmLeave())) return
  const navigation = ++settingsNavigation
  notice.value = ''
  noticeError.value = false
  choosingSpeakerClips.value = false
  speakerBeingEdited.value = null
  if (next === 'profile') {
    sessionDraft.value = null
    profileSessionId.value = row?.id ?? null
    loadingSessionDetails.value = Boolean(row)
    profileSection.value = section
    assistantDraft.value = ''
    agentHistoryShortcut.value = section === 'agents' ? agentHistoryShortcut.value + 1 : 0
  }
  page.value = next
  if (next === 'profile' && row) {
    try {
      const details = await api('/sessions/' + row.id + '/details')
      if (navigation === settingsNavigation) {
        sessionDraft.value = details
        assistantDraft.value = details.assistant_name
      }
    } catch (error) {
      if (navigation === settingsNavigation) {
        notice.value = error.message
        noticeError.value = true
      }
    } finally {
      if (navigation === settingsNavigation) loadingSessionDetails.value = false
    }
  }
  if (settingDataPages.includes(next) && !settings.value) {
    await action(async () => {
      await refreshSettings()
      const { base_url, model_name } = settings.value.model
      model.value = { base_url, model_name, api_key: '' }
    })
  }
}
function closeSettings() {
  if (busy.value || (extension.value && !extension.value.confirmLeave())) return
  settingsNavigation += 1
  dialog.value.close()
}
function openSettings() {
  if (dialog.value.open) return
  settings.value = null
  model.value = null
  notice.value = ''
  noticeError.value = false
  page.value = ''
  choosingSpeakerClips.value = false
  speakerBeingEdited.value = null
  dialog.value.showModal()
}
function voicePayload(kind) {
  const fields = kind === 'playback' ? ['tts', 'tts_voice', 'speech_rate', 'speech_pitch']
    : kind === 'recognition' ? ['asr'] : ['input', 'output']
  return { ...savedVoice.value, ...Object.fromEntries(fields.map(key => [key, settings.value.settings[key]])) }
}
function previewVoice() {
  action(async () => {
    previewing.value = true
    try {
      if (connectedVoice.value) await api('/stop', 'POST')
      await api('/preview', 'POST', voicePayload('playback'))
      notice.value = '试听结束。'
    } finally { previewing.value = false }
  })
}
function applyModel(test = false, clear = false) {
  action(async () => {
    const values = { ...model.value, api_key: clear ? '' : model.value.api_key || null }
    await api(test ? '/model/test' : '/model', test ? 'POST' : 'PUT', values)
    if (!test) {
      model.value.api_key = ''
      await refreshSettings()
    }
    notice.value = test ? '连接成功，收到实际模型回复。' : '大模型配置已保存。'
  })
}
function saveAssistantName() {
  const session = profileSessionId.value
  action(async () => {
    const result = await api('/assistant-name?session=' + encodeURIComponent(session), 'PUT', { name: assistantDraft.value })
    assistantDraft.value = result.assistant_name
    notice.value = '助理名称已保存。'
  })
}
function editConversation(row) {
  closeHistoryDrawer()
  openSettings()
  navigateSettings('profile', row)
}
function saveSessionDetails() {
  action(async () => {
    const { id, title, note } = sessionDraft.value
    sessionDraft.value = await api('/sessions/' + id + '/details', 'PUT', { title, note })
    notice.value = '对话名称和备注已保存。'
  })
}
async function retractMessage(message) {
  const id = state.value.active
  if (draft.value || state.value.correction) {
    notice.value = '请先处理输入框里已有的文字。'
    noticeError.value = true
    draftInput.value?.focus()
    return
  }
  await action(async () => {
    const fromAgent = message.role === 'agent_query'
    const result = await api('/sessions/' + id + '/messages/' + message.id + (fromAgent ? '/edit-transcript' : '/retract'), 'POST')
    drafts[id] = result.text
    if (result.cancelled) notice.value = '已撤下排队任务。改好后点发送。'
    if (result.follow_up) notice.value = '原任务保留。改好后点发送，修正内容会作为补充发给同一 Agent。'
  })
  draftInput.value?.focus()
}
function sendDraft() {
  if (!draft.value.trim()) return
  const id = state.value.active
  action(async () => {
    await api('/sessions/' + id + '/messages', 'POST', { text: draft.value })
    delete drafts[id]
  })
}
function sendOnEnter(event) {
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  if (!busy.value) sendDraft()
}
function discardCorrection() {
  if (!confirm('放弃这条已撤回的文字？')) return
  const id = state.value.active
  action(async () => {
    await api('/sessions/' + id + '/correction', 'DELETE')
    delete drafts[id]
  })
}
function saveSettings() {
  action(async () => {
    await api('/settings', 'PUT', voicePayload(page.value))
    await refreshSettings()
    notice.value = '语音设置已保存'
  })
}
function removeSession(row) {
  if (confirm('删除「' + row.title + '」的聊天记录和暂存语音？')) action(() => api('/sessions/' + row.id, 'DELETE'))
}
function editSpeaker(person) { speakerBeingEdited.value = { ...person, owner: Boolean(person.owner) } }
async function finishClipEnrollment() {
  const person = speakerBeingEdited.value
  choosingSpeakerClips.value = false
  speakerBeingEdited.value = null
  await refreshSettings()
  const updated = person && settings.value.speakers.find(row => row.id === person.id)
  if (updated) editSpeaker(updated)
  notice.value = person ? '声纹样本已更换。' : '声纹已保存，选中的聊天消息已更新称呼。'
}
function saveSpeaker() {
  action(async () => {
    const { id, name, owner } = speakerBeingEdited.value
    await api('/speakers/' + id, 'PUT', { name, owner })
    speakerBeingEdited.value = null
    await refreshSettings()
  })
}
function removeSpeaker(person) {
  if (confirm('删除「' + person.name + '」的本机声纹？')) action(async () => {
    await api('/speakers/' + person.id, 'DELETE')
    speakerBeingEdited.value = null
    await refreshSettings()
  })
}
function openAgentHistory() {
  openSettings()
  navigateSettings('profile', active.value, 'agents')
}
function settingsMessage(event) {
  if (event.origin !== window.location.origin) return
  if (event.data === 'xiaozhi-open-settings') openSettings()
  if (event.data === 'voice-open-dictations') openAgentHistory()
}
onMounted(() => {
  compactWindow.addEventListener('change', resizeHistory)
  window.addEventListener('message', settingsMessage)
  refresh()
  timer = setInterval(() => { if (!busy.value) refresh() }, 350)
})
onUnmounted(() => {
  clearInterval(timer)
  compactWindow.removeEventListener('change', resizeHistory)
  window.removeEventListener('message', settingsMessage)
})
</script>

<template>
  <div class="window" :class="{ 'history-open': historyOpen }" @keydown.esc="closeHistoryDrawer">
    <button v-if="compact && historyOpen" class="history-backdrop" aria-label="收起会话栏" tabindex="-1"
            @click="closeHistoryDrawer"></button>
    <aside class="sidebar" aria-label="会话历史">
      <div class="sidebar-header">
        <div v-if="historyOpen" class="wordmark"><span class="mark" aria-hidden="true">◉</span>
          <span class="wordmark-name">语音助手</span>
        </div>
        <button ref="historyToggle" type="button" class="outline history-toggle" aria-controls="session-history"
                :aria-expanded="historyOpen" :aria-label="historyOpen ? '收起会话栏' : '展开会话栏'"
                :title="historyOpen ? '收起会话栏' : '展开会话栏'" @click="toggleHistory">
          <span aria-hidden="true">{{ historyOpen ? '‹' : '›' }}</span>
        </button>
      </div>
      <button class="primary new" aria-label="新建对话" title="新建对话" :disabled="busy" @click="openNewChat">
        <span aria-hidden="true">＋</span><span v-if="historyOpen"> 新建对话</span>
      </button>
      <div id="session-history" v-show="historyOpen" class="session-history">
        <h2>会话历史</h2>
        <ul class="sessions">
        <li v-for="row in state.sessions" :key="row.id" :class="{ selected: state.active === row.id }">
          <button class="session" :aria-current="state.active === row.id ? 'true' : undefined" :disabled="busy"
                  @click="selectChat('/sessions/' + row.id + '/activate')">
            <strong>{{ row.assistant_name || row.title }}</strong>
            <small v-if="row.assistant_name && row.title !== row.assistant_name">{{ row.title }}</small>
            <small v-for="target in row.target_labels" :key="target" :title="target">{{ target }}</small>
            <time :datetime="row.updated_at">{{ date(row.updated_at) }}</time>
          </button>
          <button class="session-settings" :aria-label="'编辑对话 ' + row.title" title="编辑对话名称和备注"
                  :disabled="busy" @click="editConversation(row)">⋯</button>
          <button class="delete" :aria-label="'删除 ' + row.title" :disabled="busy" @click="removeSession(row)">×</button>
        </li>
        </ul>
      </div>
    </aside>
    <main class="chat">
      <header class="chat-header">
        <div class="chat-heading"><h1>{{ active?.title || assistantName }}</h1>
          <div class="live" role="status">
            <span :class="{ lit: connectedVoice }"></span>{{ phase[state.status] }}
            <small v-if="state.dispatch_target" class="header-target" :title="state.dispatch_target.name">
              {{ state.agent_mode ? '已对接' : state.discussion ? '普通聊天 · 已绑定' : '已绑定' }} {{ state.dispatch_target.agent }} · {{ state.dispatch_target.name }}
            </small>
            <small v-else-if="state.agent_mode" class="header-target">当前对话没有可用的 Agent 绑定</small>
          </div>
        </div>
        <div class="chat-actions" aria-label="对话操作">
          <button v-if="state.latest_dispatch || state.dispatch_target" class="outline" :disabled="busy"
                  :title="state.latest_dispatch?.summary || '查看这条对话的派活记录'" @click="openAgentHistory">查看记录</button>
          <button v-if="connectedVoice || voicePaused" class="outline" :disabled="busy || !active"
                  :title="voicePaused ? '重新开启这条对话的麦克风和播报' : '暂停收音和播报，Agent 任务继续运行'"
                  @click="post(voicePaused ? '/start?resume_session=' + encodeURIComponent(state.active) : '/sessions/' + state.active + '/pause')">
            {{ voicePaused ? '继续语音' : '暂停语音' }}
          </button>
          <button v-if="state.dispatch_target || state.agent_mode" class="outline" :disabled="busy || !active"
                  @click="post(ordinaryVoiceActive ? '/stop' : '/start?ordinary_chat=true')">
            {{ ordinaryVoiceActive ? '停止普通聊天' : '普通聊天' }}
          </button>
          <button class="primary" :disabled="busy || !active" @click="post(voiceButton.path)">{{ voiceButton.label }}</button>
          <button class="outline" @click="openSettings">设置</button>
        </div>
      </header>
      <section ref="scrollPane" class="conversation" aria-label="对话消息">
        <div v-if="!messages.length" class="empty">
          <h2>{{ voicePaused ? '语音已暂停' : connectedVoice ? '请直接说话' : '开始一段语音对话' }}</h2>
        </div>
        <article v-for="message in messages" :key="message.id" class="message"
                 :class="[message.role, { user: message.role === 'agent_query' }]">
          <div class="sender">{{ message.role === 'assistant' ? assistantName : message.speaker || '未知说话人' }}
            <span v-if="message.owner" class="subtle">· 主人</span>
          </div>
          <p>{{ message.text }}</p>
          <button v-if="message.role === 'user'" type="button" class="retract-message" :disabled="busy"
                  @click="retractMessage(message)">撤回并修改</button>
          <button v-if="message.role === 'agent_query'" type="button" class="retract-message" :disabled="busy"
                  @click="retractMessage(message)">改写转写</button>
          <div v-if="message.role === 'agent_result' && (message.state === 'complete' || message.open_agent)" class="report-actions">
            <button v-if="message.state === 'complete'" type="button" class="outline"
                    :disabled="busy" @click="post('/sessions/' + active.id + '/messages/' + message.id + '/replay')">回听</button>
            <button v-if="message.open_agent" type="button" class="outline"
                    :disabled="busy" @click="post('/sessions/' + active.id + '/messages/' + message.id + '/open-agent')">
              打开 {{ message.open_agent }} 原会话
            </button>
          </div>
          <span v-if="message.state === 'interrupted'" class="message-state">已中断</span>
          <span v-if="message.state === 'error'" class="message-state">回复未完成</span>
        </article>
      </section>
      <footer class="controls">
        <p v-if="state.partial && !state.correction" class="subtle" aria-live="polite">{{ state.partial }}</p>
        <p v-if="(!dialog?.open && notice) || state.error" :class="noticeError || state.error ? 'error' : 'subtle'"
           :role="noticeError || state.error ? 'alert' : 'status'">{{ notice || state.error }}</p>
        <p v-else-if="state.model_configured === false && !state.dispatch_target" class="subtle">请在设置中填写大模型 API。</p>
        <p v-if="state.correction" class="subtle" role="status">正在修改转写。修改期间语音转写会暂停自动发送。</p>
        <form class="chat-input" @submit.prevent="sendDraft">
          <textarea ref="draftInput" v-model="draft" rows="1" maxlength="12000" aria-label="手动输入消息"
                    placeholder="输入消息" :disabled="busy || !active" @keydown.enter.exact="sendOnEnter"></textarea>
          <button v-if="state.correction" type="button" class="outline" :disabled="busy" @click="discardCorrection">放弃修改</button>
          <button class="outline" :disabled="busy || !active || !draft.trim()">{{ state.correction?.agent_context ? '发送更正' : '发送' }}</button>
        </form>
      </footer>
    </main>
  </div>
  <dialog ref="newDialog" class="naming-dialog" aria-labelledby="new-chat-title">
    <form @submit.prevent="createNamedChat">
      <div class="naming-body">
        <h2 id="new-chat-title">新建对话</h2>
        <label for="new-chat-name">助理名称</label>
        <input id="new-chat-name" v-model.trim="newName" required maxlength="32" placeholder="例如：小明"
               aria-describedby="new-chat-hint" :disabled="busy" autofocus>
        <p id="new-chat-hint" class="field-hint">说出这个名字，就能切换到这条对话。</p>
        <p v-if="newError" class="error" role="alert">{{ newError }}</p>
      </div>
      <div class="naming-actions">
        <button type="button" class="outline" :disabled="busy" @click="newDialog.close()">取消</button>
        <button class="primary" :disabled="busy || !newName">创建对话</button>
      </div>
    </form>
  </dialog>
  <dialog ref="dialog" class="settings" @cancel.prevent="closeSettings" aria-labelledby="settings-title">
    <header class="settings-header">
      <button v-if="page" type="button" class="outline" :disabled="busy" @click="navigateSettings('')">‹ 设置</button>
      <h2 id="settings-title" ref="settingsTitle" tabindex="-1">{{ settingTitle }}</h2>
      <button type="button" class="outline settings-close" :disabled="busy" @click="closeSettings">关闭</button>
    </header>
    <div ref="settingsBody" class="settings-content">
      <div v-if="!page" class="settings-home">
        <section v-for="group in settingGroups" :key="group.label">
          <h3>{{ group.label }}</h3>
          <ul class="settings-links">
            <li v-for="item in group.entries" :key="item.id">
              <button type="button" :data-page="item.id" :disabled="busy" @click="navigateSettings(item.id)">
                <span><strong>{{ item.title }}</strong><small>{{ item.description }}</small></span>
                <span aria-hidden="true">›</span>
              </button>
            </li>
          </ul>
        </section>
      </div>
      <section v-else-if="page === 'profile'" class="conversation-profile">
        <p v-if="sessionDraft" class="field-hint profile-target">正在编辑「{{ sessionDraft.title }}」</p>
        <nav class="item-actions" aria-label="会话与助理设置">
          <button v-for="[id, label] in [['session', '对话名称与备注'], ['assistant', '助理名称'], ['agents', '语音派活']]"
                  :key="id" type="button" class="outline" :aria-pressed="profileSection === id" :disabled="busy"
                  @click="profileSection = id">
            {{ label }}
          </button>
        </nav>
        <template v-if="profileSection === 'session'">
          <form v-if="sessionDraft" @submit.prevent="saveSessionDetails">
            <label>对话名称<input v-model.trim="sessionDraft.title" maxlength="80" required :disabled="busy"></label>
            <label>备注<textarea v-model="sessionDraft.note" maxlength="4000" rows="4" :disabled="busy" placeholder="写下这条对话的用途或提醒"></textarea></label>
            <p class="field-hint">备注仅保存在这条会话的设置里。</p>
            <button class="primary" :disabled="busy || !sessionDraft.title">保存对话资料</button>
          </form>
          <p v-else-if="loadingSessionDetails" class="field-hint" role="status">正在读取对话资料…</p>
          <p v-else-if="!noticeError" class="field-hint">请选择一条对话，再编辑名称和备注。</p>
        </template>
        <template v-else-if="profileSection === 'assistant'">
          <form v-if="sessionDraft" @submit.prevent="saveAssistantName">
            <label>助理显示名称<input v-model.trim="assistantDraft" maxlength="32" required :disabled="busy" placeholder="语音助手"></label>
            <p class="field-hint">在语音中喊这个名字切换。改名后，原有 Agent 绑定仍可使用。</p>
            <button class="primary" :disabled="busy || !assistantDraft">保存助理名称</button>
          </form>
          <p v-else-if="loadingSessionDetails" class="field-hint" role="status">正在读取对话资料…</p>
        </template>
        <AgentSettings v-else-if="profileSection === 'agents' && profileSessionId" :key="profileSessionId"
                       :session="profileSessionId" :api="api" :action="action" :busy="busy"
                       :history-shortcut="agentHistoryShortcut" />
      </section>
      <p v-else-if="busy && !settings && settingDataPages.includes(page)"
         class="field-hint" role="status">正在读取设置…</p>
      <form v-else-if="page === 'model' && model" @submit.prevent="applyModel()">
        <p class="current-model" role="status">{{ settings.model.configured ? '当前保存 · ' + settings.model.model_name : '尚未配置普通聊天模型' }}</p>
        <label>API 地址<input v-model.trim="model.base_url" type="url" required :disabled="busy"></label>
        <label>模型名<input v-model.trim="model.model_name" required :disabled="busy"></label>
        <label>API 密钥<input v-model="model.api_key" type="password" autocomplete="new-password"
                         :placeholder="settings.model.has_api_key ? '已保存，留空继续使用' : '可填写 API 密钥'" :disabled="busy"></label>
        <p v-if="settings.model.environment_key" class="field-hint">使用系统环境中配置的 API 地址时，测试可以留空密钥。</p>
        <div class="item-actions">
          <button class="primary" :disabled="busy">保存大模型</button>
          <button type="button" class="outline" :disabled="busy || !model.base_url || !model.model_name" @click="applyModel(true)">测试连接</button>
          <button v-if="settings.model.has_api_key" type="button" class="outline" :disabled="busy" @click="applyModel(false, true)">清除密钥</button>
        </div>
      </form>
      <form v-else-if="page === 'playback' && settings" @submit.prevent="saveSettings">
        <p class="current-model" role="status">{{ state.voice_runtime ? '当前播报 · ' + state.voice_runtime.tts + ' · ' + state.voice_runtime.tts_precision : '正在确认当前播报模型' }}</p>
        <label>
          <span>语音合成模型</span>
          <span class="field-hint">把文字转换成声音，决定支持哪些音色和语言。</span>
          <select v-model="settings.settings.tts" :disabled="busy"
                  @change="settings.settings.tts_voice = settings.ttsChoices[$event.target.value].voices[0]">
            <optgroup v-for="group in voiceModelGroups(settings.ttsChoices, ['melo', 'zipvoice'])" :key="group.label" :label="group.label">
              <option v-for="[key, provider] in group.entries" :key="key" :value="key" :disabled="!provider.installed">
                {{ provider.label }} · {{ provider.precision }}{{ provider.installed ? '' : ' · 缺少文件' }} · {{ provider.local ? '本地' : '联网' }}
              </option>
            </optgroup>
          </select>
        </label>
        <p v-if="synthesisNotes[settings.settings.tts]" class="field-hint">{{ synthesisNotes[settings.settings.tts] }}</p>
        <div class="voice-choice">
          <label v-if="chosenVoice?.voices.length > 1">
            <span>音色</span>
            <span class="field-hint">选择谁的声音来读。</span>
            <select v-model="settings.settings.tts_voice" :disabled="busy">
              <option v-for="voice in chosenVoice.voices" :key="voice" :value="voice">{{ voice }}</option>
            </select>
          </label>
          <div v-else>
            <span class="field-label">音色</span>
            <p>{{ settings.settings.tts_voice }} <small>· 固定音色</small></p>
            <p class="field-hint">此模型只有一种声音。</p>
          </div>
          <button type="button" class="outline" :disabled="busy || !chosenVoice?.installed" @click="previewVoice">
            {{ previewing ? '正在试听…' : connectedVoice ? '停止交谈并试听' : '试听当前音色' }}
          </button>
        </div>
        <p class="field-hint">试听使用当前选项，播放同一句示例。保存后用于正式播报。</p>
        <details class="settings-details">
          <summary>语速与音高</summary>
          <label>语速 {{ chosenVoice?.rate ? settings.settings.speech_rate + '%' : '不可用' }}
            <input v-model.number="settings.settings.speech_rate" type="range" min="-25" max="60" :disabled="busy || !chosenVoice?.rate">
          </label>
          <label>音高 {{ chosenVoice?.pitch ? settings.settings.speech_pitch + ' 半音' : '不可用' }}
            <input v-model.number="settings.settings.speech_pitch" type="range" min="-6" max="6" :disabled="busy || !chosenVoice?.pitch">
          </label>
        </details>
        <p v-if="settings.audioError" class="error">{{ settings.audioError }}</p>
        <button class="primary" :disabled="busy">保存播报设置</button>
      </form>
      <form v-else-if="page === 'recognition' && settings" @submit.prevent="saveSettings">
        <p class="current-model" role="status">{{ state.voice_runtime ? '当前识别 · ' + state.voice_runtime.asr + ' · ' + state.voice_runtime.asr_precision : '正在确认当前识别模型' }}</p>
        <label>语音识别模型
          <select v-model="settings.settings.asr" :disabled="busy">
            <optgroup v-for="group in voiceModelGroups(settings.asrChoices, ['paraformer-int8', 'dolphin-int8'])" :key="group.label" :label="group.label">
              <option v-for="[key, provider] in group.entries" :key="key" :value="key" :disabled="!provider.installed">
                {{ provider.label }} · {{ provider.precision }}{{ provider.installed ? '' : ' · 缺少文件' }} · {{ provider.local ? '本地' : '联网' }}
              </option>
            </optgroup>
          </select>
        </label>
        <p class="field-hint">{{ recognitionNotes[settings.settings.asr] || '保存后说同一句话，对比最终转写和出字速度。' }}</p>
        <button class="primary" :disabled="busy">保存识别模型</button>
      </form>
      <form v-else-if="page === 'devices' && settings" @submit.prevent="saveSettings">
        <label v-for="[kind, title] in [['input', '麦克风'], ['output', '扬声器']]" :key="kind">{{ title }}
          <select v-model="settings.settings[kind]" :disabled="busy">
            <option value="">系统默认</option>
            <option v-if="settings.settings[kind] && !settings.devices[kind].some(d => d.id === settings.settings[kind])"
                    :value="settings.settings[kind]">{{ settings.settings[kind] }}（请检查设备）</option>
            <option v-for="device in settings.devices[kind]" :key="device.id" :value="device.id">{{ device.name }}</option>
          </select>
        </label>
        <p v-if="settings.audioError" class="error">{{ settings.audioError }}</p>
        <button class="primary" :disabled="busy">保存音频设备</button>
      </form>
      <section v-else-if="page === 'speakers' && settings" class="speaker-page">
        <p v-if="!settings.voiceReady" class="error">本机声纹服务暂不可用，仍可交谈。</p>
        <VoiceprintEnrollment v-if="choosingSpeakerClips" :api="api" :action="action" :busy="busy"
                              :connected="connectedVoice" :ready="settings.voiceReady" :sessions="state.sessions"
                              :active="state.active" :person="speakerBeingEdited" :saved="finishClipEnrollment"
                              :owner-name="settings.speakers.find(person => person.owner)?.name"
                              @back="choosingSpeakerClips = false" />
        <template v-else-if="!speakerBeingEdited">
          <div class="section-toolbar">
            <p>{{ settings.speakers.length ? '选择说话人查看或修改资料。' : '还没有录入声纹。' }}</p>
            <button class="primary" :disabled="busy" @click="choosingSpeakerClips = true">从聊天语音录入</button>
          </div>
          <ul class="settings-links">
            <li v-for="person in settings.speakers" :key="person.id">
              <button :disabled="busy" @click="editSpeaker(person)">
                <span><strong>{{ person.name }}</strong><small v-if="person.owner">主人</small></span><span aria-hidden="true">›</span>
              </button>
            </li>
          </ul>
        </template>
        <form v-else @submit.prevent="saveSpeaker">
          <label>说话人名称 <input v-model="speakerBeingEdited.name" required maxlength="24" :disabled="busy"></label>
          <label class="check"><input v-model="speakerBeingEdited.owner" type="checkbox" :disabled="busy"> 标为主人身份（可选）</label>
          <div class="item-actions">
            <button class="primary" :disabled="busy">保存声纹资料</button>
            <button type="button" class="outline" :disabled="busy" @click="speakerBeingEdited = null">返回列表</button>
          </div>
          <details class="settings-details">
            <summary>录入样本</summary>
            <p v-if="!speakerBeingEdited.has_sample" class="field-hint">这个声纹没有试听样本，可以从聊天中选一段。</p>
            <p v-else-if="connectedVoice" class="field-hint">停止交谈后可以试听录入样本。</p>
            <div class="item-actions">
              <button type="button" class="outline" :disabled="busy || connectedVoice || !speakerBeingEdited.has_sample"
                      @click="post('/speakers/' + speakerBeingEdited.id + '/preview')">试听样本</button>
              <button type="button" class="outline" :disabled="busy" @click="choosingSpeakerClips = true">从聊天更换样本</button>
              <button type="button" class="outline" :disabled="busy" @click="removeSpeaker(speakerBeingEdited)">删除声纹</button>
            </div>
          </details>
        </form>
      </section>
      <ContextSettings v-else-if="page === 'prompt' || page === 'memory'" :key="page" :kind="page"
                       :api="api" :action="action" :busy="busy" :session="active" />
      <ExtensionSettings v-else-if="page === 'skills' || page === 'mcp'" :key="page" ref="extension" :kind="page" :api="api" />
    </div>
    <p v-if="notice" class="settings-feedback" :class="{ error: noticeError }" role="status">{{ notice }}</p>
  </dialog>
</template>
