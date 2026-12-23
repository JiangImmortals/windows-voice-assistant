<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'

const props = defineProps({ api: Function, action: Function, busy: Boolean, connected: Boolean,
  ready: Boolean, sessions: Array, active: String, person: Object, ownerName: String, saved: Function })
const emit = defineEmits(['back'])
const data = ref(null)
const selected = ref([])
const session = ref('')
const naming = ref(false)
const name = ref('')
const owner = ref(false)
const playing = ref(null)
const heading = ref(null)
const sessionsWithClips = computed(() => props.sessions.filter(row => data.value?.clips.some(clip => clip.session === row.id)))
const visibleClips = computed(() => data.value?.clips.filter(clip => !session.value || clip.session === session.value) ?? [])
const time = value => new Date(value).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })
const title = id => props.sessions.find(row => row.id === id)?.title

function load() {
  props.action(async () => {
    const firstLoad = !data.value
    data.value = await props.api('/chat-voice-clips')
    selected.value = selected.value.filter(id => data.value.clips.some(clip => clip.id === id))
    if (firstLoad && sessionsWithClips.value.some(row => row.id === props.active)) session.value = props.active
    if (!sessionsWithClips.value.some(row => row.id === session.value)) session.value = ''
  })
}
function preview(id) {
  props.action(async () => {
    playing.value = id
    try {
      if (props.connected) await props.api('/stop', 'POST')
      await props.api('/chat-voice-clips/' + id + '/preview', 'POST')
    } finally { playing.value = null }
  })
}
function save() {
  props.action(async () => {
    const path = props.person ? '/speakers/' + props.person.id + '/replace-from-chat' : '/speakers/from-chat'
    const details = props.person ? {} : { name: name.value, owner: owner.value }
    await props.api(path, 'POST', { ...details, clip_ids: selected.value })
    await props.saved()
  })
}
watch(naming, async () => { await nextTick(); heading.value?.focus() })
onMounted(() => { heading.value?.focus(); load() })
</script>

<template>
  <section v-if="!naming" class="voiceclip-picker">
    <div class="section-toolbar">
      <h3 ref="heading" tabindex="-1">{{ person ? '选择新样本' : '从聊天选择语音' }}</h3>
      <button type="button" class="outline" :disabled="busy" @click="emit('back')">返回</button>
    </div>
    <p v-if="!data && busy" class="field-hint">正在读取本机语音…</p>
    <template v-if="data">
      <p v-if="!data.clips.length" class="field-hint">还没有可选语音。先在聊天里说一句，等转写出现后再来选择。早期聊天只保存了文字。</p>
      <template v-else>
        <p class="field-hint" id="voiceclip-hint">先试听，再勾选同一个人的语音，最多 {{ data.limit }} 条。</p>
        <label>会话
          <select v-model="session" :disabled="busy">
            <option value="">全部会话</option>
            <option v-for="row in sessionsWithClips" :key="row.id" :value="row.id">{{ row.title }}</option>
          </select>
        </label>
        <ul class="voiceclip-list" aria-label="可选聊天语音" aria-describedby="voiceclip-hint">
          <li v-for="clip in visibleClips" :key="clip.id" :class="{ checked: selected.includes(clip.id) }">
            <label class="check">
              <input v-model="selected" type="checkbox" :value="clip.id"
                     :disabled="busy || (selected.length >= data.limit && !selected.includes(clip.id))">
              <span><strong>{{ clip.text }}</strong>
                <small>{{ [!session && title(clip.session), time(clip.captured_at), clip.speaker, clip.seconds + ' 秒'].filter(Boolean).join(' · ') }}</small>
              </span>
            </label>
            <button type="button" class="outline" :disabled="busy" :aria-label="'试听 ' + clip.text" @click="preview(clip.id)">
              {{ playing === clip.id ? '正在试听…' : connected ? '停麦并试听' : '试听' }}
            </button>
          </li>
        </ul>
      </template>
      <p class="field-hint">聊天语音只在这台电脑暂存，最多 {{ data.retention_hours }} 小时或最近 {{ data.retention_limit }} 条。录入后，声纹和所选样本会本机保留。</p>
    </template>
    <div class="item-actions">
      <button v-if="data?.clips.length" type="button" class="primary" :disabled="busy || !selected.length"
              @click="naming = true">下一步 · 已选 {{ selected.length }} 条</button>
      <button type="button" class="outline" :disabled="busy" @click="load">刷新语音</button>
    </div>
  </section>
  <form v-else @submit.prevent="save">
    <h3 ref="heading" tabindex="-1">{{ person ? '更换「' + person.name + '」的样本' : '设置说话人称呼' }}</h3>
    <p class="field-hint">已选择 {{ selected.length }} 条语音。保存后，所选消息也会显示这个人的称呼。</p>
    <template v-if="!person">
      <label>说话人称呼 <input v-model.trim="name" placeholder="例如小明" required maxlength="24" :disabled="busy"></label>
      <label class="check"><input v-model="owner" type="checkbox" :disabled="busy"> 标为主人（可选）</label>
      <p v-if="owner && ownerName" class="field-hint">保存后，主人标记会从「{{ ownerName }}」移到这位说话人。</p>
    </template>
    <p v-if="connected" class="field-hint">交谈中保存声纹，会重新连接语音以应用变更。</p>
    <div class="item-actions">
      <button class="primary" :disabled="busy || !ready">{{ person ? '保存新样本' : '保存声纹' }}</button>
      <button type="button" class="outline" :disabled="busy" @click="naming = false">返回选择</button>
    </div>
  </form>
</template>
