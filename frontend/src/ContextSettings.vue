<script setup>
import { onMounted, ref, watch } from 'vue'

const props = defineProps({ api: Function, action: Function, busy: Boolean, session: Object, kind: String })
const prompt = ref(null)
const promptText = ref('')
const short = ref(null)
const long = ref(null)
const draft = ref({ id: null, text: '', enabled: true })
const editing = ref(false)

function setPrompt(value) {
  prompt.value = value
  promptText.value = value.text
}
async function loadShort(id) {
  short.value = null
  if (!id) return
  const memory = await props.api('/sessions/' + id + '/memory')
  if (props.session?.id === id) short.value = memory
}
watch(() => props.session?.id, id => { if (props.kind === 'memory') loadShort(id).catch(() => {}) })
onMounted(() => props.action(async () => {
  if (props.kind === 'prompt') setPrompt(await props.api('/prompt'))
  else {
    long.value = await props.api('/memory')
    await loadShort(props.session?.id)
  }
}))
function savePrompt(reset = false) {
  props.action(async () => setPrompt(await props.api('/prompt', reset ? 'DELETE' : 'PUT', reset ? undefined : { text: promptText.value })))
}
function changeShort(clear = false) {
  const id = props.session?.id
  if (!id || (clear && !confirm('清空本会话的对话记忆？聊天记录仍可查看。'))) return
  props.action(async () => {
    const result = await props.api('/sessions/' + id + '/memory', clear ? 'DELETE' : 'PUT', clear ? undefined : { text: short.value.summary })
    if (props.session?.id === id) short.value = result
  })
}
function enableLong(enabled) {
  props.action(async () => { long.value = await props.api('/memory', 'PUT', { enabled }) })
}
function saveLong() {
  props.action(async () => {
    const { id, text, enabled } = draft.value
    long.value = await props.api('/memory' + (id ? '/' + id : ''), id ? 'PUT' : 'POST', { text, enabled })
    draft.value = { id: null, text: '', enabled: true }
    editing.value = false
  })
}
function removeLong(id) {
  if (confirm('删除这条长期记忆？')) props.action(async () => {
    long.value = await props.api('/memory/' + id, 'DELETE')
    if (draft.value.id === id) draft.value = { id: null, text: '', enabled: true }
    editing.value = false
  })
}
</script>

<template>
  <section v-if="prompt" class="settings-document prompt-editor">
    <p class="subtle">下一轮使用{{ prompt.source === 'custom' ? '已保存的自定义提示词' : '默认配置（空白）' }}。</p>
    <form class="document-form" @submit.prevent="savePrompt()">
      <label>提示词<textarea v-model="promptText" maxlength="12000" :disabled="busy"></textarea></label>
      <div class="item-actions">
        <button class="primary" :disabled="busy">保存提示词</button>
        <button type="button" class="outline" :disabled="busy || prompt.source === 'default'" @click="savePrompt(true)">恢复默认</button>
      </div>
    </form>
  </section>
  <details v-if="short && session" class="settings-details memory-details">
    <summary>短期记忆</summary>
    <p class="subtle">「{{ session.title }}」 · 当前上下文 {{ short.messages_in_context }} 条消息</p>
    <form @submit.prevent="changeShort()">
      <label>会话摘要<textarea v-model="short.summary" maxlength="8000" :disabled="busy"></textarea></label>
      <div class="item-actions">
        <button class="primary" :disabled="busy">保存摘要</button>
        <button type="button" class="outline" :disabled="busy" @click="changeShort(true)">清空短期记忆</button>
      </div>
    </form>
  </details>
  <details v-if="long" class="settings-details memory-details">
    <summary>长期记忆 · {{ long.enabled ? "已启用" : "已停用" }}</summary>
    <label class="check">
      <input type="checkbox" :checked="long.enabled" :disabled="busy" @change="enableLong($event.target.checked)"> 跨会话使用已保存的长期记忆
    </label>
    <ul v-if="long.items.length" class="setting-items">
      <li v-for="item in long.items" :key="item.id">
        <p>{{ item.text }} <span class="subtle">{{ item.enabled ? '· 已启用' : '· 已停用' }}</span></p>
        <div class="item-actions">
          <button class="outline" :disabled="busy" @click="draft = {...item, enabled: Boolean(item.enabled)}; editing = true">编辑</button>
          <button class="outline" :disabled="busy" @click="removeLong(item.id)">删除</button>
        </div>
      </li>
    </ul>
    <button v-if="!editing" type="button" class="outline" :disabled="busy" @click="editing = true">新增记忆</button>
    <form v-else @submit.prevent="saveLong">
      <label>{{ draft.id ? '编辑记忆' : '新增记忆' }}<textarea v-model="draft.text" required maxlength="4000" :disabled="busy"></textarea></label>
      <label class="check"><input v-model="draft.enabled" type="checkbox" :disabled="busy"> 启用此条记忆</label>
      <div class="item-actions">
        <button class="primary" :disabled="busy || !draft.text.trim()">{{ draft.id ? '保存修改' : '新增长期记忆' }}</button>
        <button type="button" class="outline" :disabled="busy" @click="draft = {id: null, text: '', enabled: true}; editing = false">取消</button>
      </div>
    </form>
  </details>
</template>
