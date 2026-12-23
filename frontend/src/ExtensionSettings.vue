<script setup>
import { computed, nextTick, onMounted, ref } from 'vue'

const props = defineProps({ api: Function, kind: String })
const isSkill = computed(() => props.kind === 'skills')
const base = computed(() => '/' + props.kind)
const entries = ref([])
const entry = ref(null)
const file = ref(null)
const original = ref('')
const draft = ref('')
const secret = ref('')
const clearSecret = ref(false)
const busy = ref(false)
const feedback = ref('')
const failed = ref(false)
const picker = ref(null)
const heading = ref(null)
const activeTool = ref(null)
const args = ref('{}')
const output = ref('')
const itemPath = computed(() => base.value + '/' + entry.value?.id)
const dirty = computed(() => draft.value !== original.value || Boolean(secret.value) || clearSecret.value)

async function perform(fn) {
  if (busy.value) return
  busy.value = true
  feedback.value = ''
  failed.value = false
  try { await fn() }
  catch (error) {
    feedback.value = error.message
    failed.value = true
  } finally { busy.value = false }
}
async function refresh() {
  entries.value = await props.api(base.value)
  if (entry.value?.id) entry.value = entries.value.find(item => item.id === entry.value.id) ?? null
}
onMounted(() => perform(refresh))
function setFile(saved) {
  file.value = saved
  original.value = draft.value = saved.text
  secret.value = ''
  clearSecret.value = false
}
async function openEntry(item) {
  const saved = await props.api(base.value + '/' + item.id + '/file')
  entry.value = item
  setFile(saved)
  activeTool.value = null
  output.value = ''
  await nextTick()
  heading.value?.focus()
}
function back() {
  if (dirty.value && !confirm('返回列表并放弃未保存的修改？')) return
  entry.value = null
  activeTool.value = null
  feedback.value = ''
}
function addMcp() {
  entry.value = { id: '', name: '新增 MCP 连接' }
  setFile({ path: '', revision: '', text: JSON.stringify({
    name: '', transport: 'http', address: 'http://127.0.0.1:3000/mcp', args: [],
  }, null, 2) })
}
function importSkill(event) {
  const selected = event.target.files[0]
  event.target.value = ''
  if (!selected) return
  perform(async () => {
    if (selected.size > 96000) throw new Error('请选择 96 KB 以内的 SKILL.md。')
    const existing = new Set(entries.value.map(item => item.id))
    entries.value = await props.api(base.value, 'POST', { source: selected.name, markdown: await selected.text() })
    await openEntry(entries.value.find(item => !existing.has(item.id)))
  })
}
function save() {
  perform(async () => {
    const existing = Boolean(entry.value.id)
    const values = { text: draft.value, revision: file.value.revision, secret: clearSecret.value ? '' : secret.value || null }
    const saved = await props.api(existing ? itemPath.value + '/file' : base.value + '/file', existing ? 'PUT' : 'POST', values)
    if (!existing) entry.value = { id: saved.id }
    setFile(saved)
    await refresh()
    activeTool.value = null
    feedback.value = '文件已保存并应用。'
  })
}
function reload() {
  if (dirty.value && !confirm('放弃编辑器中的修改，重新读取磁盘文件？')) return
  perform(async () => {
    setFile(await props.api(itemPath.value + '/file'))
    feedback.value = '已读取磁盘文件。点击保存可校验并应用。'
  })
}
function openNotepad() {
  perform(async () => {
    await props.api(itemPath.value + '/file/open', 'POST')
    feedback.value = '在记事本保存后，请回来点「重新读取」，再点「保存并应用」。'
  })
}
function toggle() {
  perform(async () => {
    await props.api(itemPath.value + (isSkill.value ? '' : '/enabled'), 'PUT', { enabled: !entry.value.enabled })
    await refresh()
    if (!entry.value.enabled) activeTool.value = null
  })
}
function remove() {
  if (!confirm('移除「' + entry.value.name + '」及其配置文件？')) return
  perform(async () => {
    await props.api(itemPath.value, 'DELETE')
    entry.value = null
    await refresh()
  })
}
function test() {
  perform(async () => {
    try { entries.value = await props.api(itemPath.value + '/test', 'POST') }
    finally { await refresh() }
  })
}
function chooseTool(tool) {
  activeTool.value = tool
  args.value = '{}'
  output.value = ''
}
function runTool() {
  perform(async () => {
    let input
    try { input = JSON.parse(args.value) }
    catch { throw new Error('工具参数必须是 JSON 对象。') }
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('工具参数必须是 JSON 对象。')
    const result = await props.api(itemPath.value + '/call', 'POST', { name: activeTool.value.name, arguments: input })
    output.value = result.text || (result.has_non_text ? '工具返回了非文本结果。' : '工具执行成功，未返回文本。')
  })
}
defineExpose({ confirmLeave: () => !entry.value || !dirty.value || confirm('放弃未保存的配置文件修改？') })
</script>

<template>
  <section class="extension-page" :class="{ 'settings-document': entry }">
    <template v-if="!entry">
      <div class="section-toolbar">
        <p>{{ isSkill ? '选择条目编辑它的 SKILL.md。' : '选择连接编辑 JSON 配置。' }}</p>
        <input v-if="isSkill" ref="picker" type="file" accept=".md,text/markdown" hidden @change="importSkill">
        <button class="outline" :disabled="busy" @click="isSkill ? picker.click() : addMcp()">
          {{ isSkill ? '导入 Skill' : '新增连接' }}
        </button>
      </div>
      <ul v-if="entries.length" class="settings-links">
        <li v-for="item in entries" :key="item.id">
          <button type="button" :disabled="busy" @click="perform(() => openEntry(item))">
            <span><strong>{{ item.name }}</strong><small>{{ isSkill ? item.description : item.transport === 'stdio' ? '本地 stdio' : 'Streamable HTTP' }}</small></span>
            <small>{{ item.enabled ? '已启用' : '已停用' }}</small><span aria-hidden="true">›</span>
          </button>
        </li>
      </ul>
      <p v-else-if="!busy" class="subtle">{{ isSkill ? '还没有导入 Skill。' : '还没有添加 MCP 连接。' }}</p>
    </template>

    <template v-else>
      <button type="button" class="outline" :disabled="busy" @click="back">‹ 返回列表</button>
      <h3 ref="heading" tabindex="-1">{{ entry.name }}</h3>
      <p v-if="isSkill && entry.source" class="subtle">来源 {{ entry.source }}</p>
      <p v-if="file.path" class="file-path" :title="file.path">{{ file.path }}</p>
      <form class="document-form" @submit.prevent="save">
        <label>{{ isSkill ? 'SKILL.md' : 'MCP 配置 JSON' }}
          <textarea v-model="draft" class="file-editor" spellcheck="false" :disabled="busy" required></textarea>
        </label>
        <details v-if="!isSkill">
          <summary>密钥与配置说明</summary>
          <p class="subtle">transport 使用 http 或 stdio。address 填 MCP 网址或程序路径，args 填启动参数数组。</p>
          <label>Bearer 密钥或 stdio 环境变量 JSON
            <input v-model="secret" type="password" autocomplete="new-password"
                   :placeholder="entry.has_secret ? '已加密保存' : '可选'" :disabled="busy || clearSecret">
          </label>
          <label v-if="entry.has_secret" class="check">
            <input v-model="clearSecret" type="checkbox" :disabled="busy">清除已存密钥
          </label>
        </details>
        <div class="item-actions">
          <button class="primary" :disabled="busy">保存并应用</button>
          <button v-if="entry.id" type="button" class="outline" :disabled="busy" @click="openNotepad">用记事本打开</button>
          <button v-if="entry.id" type="button" class="outline" :disabled="busy" @click="reload">重新读取</button>
        </div>
      </form>
      <details v-if="entry.id" class="extension-options">
        <summary>{{ isSkill ? '管理此 Skill' : '连接与工具' }} · {{ entry.enabled ? '已启用' : '已停用' }}</summary>
        <div class="item-actions">
          <button class="outline" :disabled="busy" @click="toggle">{{ entry.enabled ? '停用' : '启用' }}</button>
          <button v-if="!isSkill" class="outline" :disabled="busy || !entry.enabled" @click="test">测试连接</button>
          <button class="outline" :disabled="busy" @click="remove">移除</button>
        </div>
        <template v-if="!isSkill">
          <p v-if="entry.status?.error" class="error">{{ entry.status.error }}</p>
          <p v-else-if="entry.status?.ok" class="subtle">连接成功 · {{ entry.status.tools.length }} 个工具</p>
          <ul v-if="entry.status?.tools?.length" class="settings-links">
            <li v-for="tool in entry.status.tools" :key="tool.name">
              <button :disabled="busy || !entry.enabled" @click="chooseTool(tool)">
                <span><strong>{{ tool.name }}</strong><small>{{ tool.description }}</small></span><span aria-hidden="true">›</span>
              </button>
            </li>
          </ul>
          <form v-if="activeTool && entry.enabled" @submit.prevent="runTool">
            <h4>{{ activeTool.name }}</h4>
            <details><summary>参数结构</summary><pre>{{ JSON.stringify(activeTool.schema, null, 2) }}</pre></details>
            <label>参数 JSON<textarea v-model="args" rows="3" :disabled="busy"></textarea></label>
            <button class="primary" :disabled="busy">运行一次</button>
            <pre v-if="output">{{ output }}</pre>
          </form>
        </template>
      </details>
    </template>
    <p v-if="feedback" :class="{ error: failed }" role="status">{{ feedback }}</p>
  </section>
</template>
