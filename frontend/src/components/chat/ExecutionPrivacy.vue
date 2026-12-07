<script setup lang="ts">
/** 详情面板「脱敏」：当前会话的脱敏情况（只读）。哪些文件、哪些列、怎么处理、每次发送前检查的结果，都写清楚。 */
import { ChevronRight, Folder, FolderOpen, RefreshCw, Search, ShieldAlert, ShieldCheck, ShieldOff, X } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { conversationApi } from '@/api'
import { errorText } from '@/api/http'
import type { ConversationDetail, PrivacyOverview } from '@/api/types'
import MascotLoader from '@/components/brand/MascotLoader.vue'
import type { UiMessage } from '@/composables/chatModel'
import { OUTPUT_FOLDER_THRESHOLD } from '@/composables/deliveryFiles'
import { cachedOverview, rememberOverview } from '@/composables/privacyOverviewCache'
import { formatCount, protectedColumnCount } from '@/composables/privacyPresentation'

import PrivacyFiles from './PrivacyFiles.vue'
import PrivacySendsDialog from './PrivacySendsDialog.vue'

const props = defineProps<{ detail: ConversationDetail | null; message: UiMessage | null }>()

const overview = ref<PrivacyOverview | null>(cachedOverview(props.detail?.id))   // 有上次的结果就先显示，后台再刷新
const loading = ref(false)
const error = ref('')
let inflight = false
let queued = false
let gone = false
let timer = 0

/**
 * 同一时刻只有一个请求在飞：机器慢、一次要十几秒时，定时刷新不能一个接一个地把上一个请求作废（结果永远来不及显示，只剩转圈）。
 * 定时、切回窗口这类「顺便刷新」遇到上一次还没回来就直接跳过；文件变了、对话换了这类必须反映的变化（force）会在这一次结束后立即补一次。
 */
async function load(force = true) {
  if (inflight) {
    if (force) queued = true
    return
  }
  inflight = true
  loading.value = true
  try {
    do {
      queued = false
      const id = props.detail?.id
      if (!id) break
      try {
        const data = await conversationApi.privacy(id)
        if (props.detail?.id !== id) queued = true      // 等的时候换了对话：这份结果不是要的，重来
        else { overview.value = data; error.value = ''; rememberOverview(id, data) }
      } catch (err) {
        if (props.detail?.id === id) error.value = errorText(err)
      }
    } while (queued && !gone)
  } finally {
    inflight = false
    loading.value = false
  }
}

// 本轮对话进行中时，每隔几秒刷新一次；结束、有新文件、脱敏结果到达时立即刷新。
const streaming = computed(() => props.message?.streaming === true)
function schedule() {
  clearTimeout(timer)
  if (!streaming.value) return
  timer = window.setTimeout(async () => { await load(false); schedule() }, 2500)   // 等上一次回来再排下一次，不会越积越多
}
const fileKey = computed(() => (props.detail?.files ?? []).map((file) => file.file_id).join(','))
watch(() => props.detail?.id, (id) => { overview.value = cachedOverview(id); void load() })
watch(streaming, () => { void load(); schedule() })
watch([fileKey, () => props.message?.privacy], () => { void load() })
// 客户文件页里改了某个文件的列脱敏，这里要同步：回到这个页面时立即刷新，开着的时候也隔几秒刷新一次
const onVisible = () => { if (document.visibilityState === 'visible') void load(false) }
let idle = 0
onMounted(() => {
  void load(); schedule()
  document.addEventListener('visibilitychange', onVisible)
  window.addEventListener('focus', onVisible)
  idle = window.setInterval(onVisible, 8000)
})
onBeforeUnmount(() => {
  gone = true
  clearTimeout(timer); clearInterval(idle)
  document.removeEventListener('visibilitychange', onVisible)
  window.removeEventListener('focus', onVisible)
})

const failed = computed(() => overview.value?.files.some((file) => file.status === 'failed') ?? false)
// 模型脱敏这一块的一句话：被拦截时标红，否则写发了几次
const sendStatus = computed(() => {
  const totals = overview.value?.totals
  if (!totals) return null
  if (totals.blocked > 0) return { error: true, text: `${formatCount(totals.blocked)} 次发送被拦截，这些内容没有发给模型` }
  return { error: false, text: totals.requests ? `发给模型的 ${formatCount(totals.requests)} 次请求全部通过检查` : '还没有向模型发送请求' }
})
// 两个环节分开：上传的文件先脱敏；之后每次发给 AI 前，再把文件之外的内容（对话、工具结果、说明）查一遍，文件之外的敏感内容在这里补上
const fileNumbers = computed(() => {
  const totals = overview.value?.totals
  return totals ? [
    { label: '脱敏的列', value: totals.columns, warn: false },
    { label: '替换的值', value: totals.values, warn: false },
  ] : []
})
const sendNumbers = computed(() => {
  const totals = overview.value?.totals
  return totals ? [
    { label: '发送次数', value: totals.requests, warn: false },
    { label: '脱敏', value: totals.sent_values ?? 0, warn: false },
    { label: '拦截', value: totals.blocked, warn: totals.blocked > 0 },
  ] : []
})
type DetailTab = 'sends' | 'blocks'
const showSends = ref<false | DetailTab>(false)
const hasDetail = computed(() => { const totals = overview.value?.totals
  return (totals?.sent_values ?? 0) > 0 || (totals?.blocked ?? 0) > 0 })
const firstTab = computed<DetailTab>(() => { const totals = overview.value?.totals
  return (totals?.sent_values ?? 0) > 0 ? 'sends' : 'blocks' })

// 输入（含期望结果）和输出分开列；仅展示真正有脱敏列（或识别失败）的文件，无需替换的不展示
const fileGroups = computed(() => {
  const files = (overview.value?.files ?? [])
    .filter((file) => protectedColumnCount(file) > 0 || file.status === 'failed')
    .map((file) => (file.status === 'ready' ? { ...file, sheets: file.sheets.filter((sheet) => sheet.columns.length > 0) } : file))
  return [
    { key: 'input', label: '输入文件', files: files.filter((file) => file.kind !== 'output') },
    { key: 'output', label: '输出文件', files: files.filter((file) => file.kind === 'output') },
  ].filter((group) => group.files.length)
})
const outputPrivacyOpen = ref(false)
const outputPrivacyQuery = ref('')
function filteredOutputPrivacyFiles(files: NonNullable<PrivacyOverview['files']>) {
  const q = outputPrivacyQuery.value.trim().toLowerCase()
  return q ? files.filter((file) => file.filename.toLowerCase().includes(q)) : files
}
</script>

<template>
  <section class="flex flex-1 shrink-0 flex-col gap-5" aria-label="脱敏">
    <p v-if="error" class="break-words rounded-xl bg-error/5 px-3 py-2 text-xs leading-5 text-error" role="alert">{{ error }}</p>

    <MascotLoader v-if="!overview && loading" class="py-6" />

    <template v-else-if="overview">
      <section class="grid gap-2.5" aria-label="文件脱敏">
        <div class="flex items-center justify-between gap-2 px-0.5">
          <h4 class="text-[13px] font-medium leading-7 text-ink">文件脱敏</h4>
          <button type="button" class="icon-btn size-7" :disabled="loading" title="刷新" aria-label="刷新脱敏情况" @click="load()">
            <RefreshCw class="size-3.5" :class="{ 'animate-spin': loading }" />
          </button>
        </div>
        <div v-if="overview.enabled === false" class="flex items-center gap-2 rounded-xl bg-paper px-3 py-2.5 text-[13px] leading-5 text-mute" data-testid="privacy-off">
          <ShieldOff class="size-4 shrink-0" aria-hidden="true" />脱敏已关闭，上传的文件不做脱敏处理
        </div>
        <template v-else>
          <p v-if="failed" class="flex items-start gap-2 rounded-xl bg-error/5 px-3 py-2.5 text-[13px] leading-5 text-error" role="alert">
            <ShieldAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />有文件脱敏失败，相关处理已停止，没有数据发给模型
          </p>
          <dl class="grid grid-cols-2 gap-2">
            <div v-for="item in fileNumbers" :key="item.label" class="min-w-0 rounded-xl border border-line px-3 py-2.5">
              <dd class="text-xl font-medium tabular-nums tracking-tight">{{ formatCount(item.value) }}</dd>
              <dt class="mt-0.5 text-[11px] text-faint">{{ item.label }}</dt>
            </div>
          </dl>
          <p class="px-0.5 text-xs leading-5 text-faint" data-testid="privacy-mode">
            {{ overview.mode === 'rules' ? '未配置脱敏模型，仅使用内置规则' : `识别模型：${overview.model ?? '已配置'}` }}
          </p>
          <div v-for="group in fileGroups" :key="group.key" class="min-w-0">
            <div class="label-mini mb-2 mt-1 flex items-center gap-2">{{ group.label }}<span class="font-normal tabular-nums tracking-normal">{{ group.files.length }}</span></div>
            <div v-if="group.key === 'output' && group.files.length > OUTPUT_FOLDER_THRESHOLD" class="overflow-hidden rounded-xl border border-line bg-white">
              <button
                type="button"
                class="flex w-full items-center gap-2.5 px-3 py-2.5 text-left transition hover:bg-paper/60"
                :aria-expanded="outputPrivacyOpen"
                @click="outputPrivacyOpen = !outputPrivacyOpen"
              >
                <span class="flex size-7 shrink-0 items-center justify-center rounded-lg bg-[#fff5db] text-[#b57400]">
                  <FolderOpen v-if="outputPrivacyOpen" class="size-4" aria-hidden="true" />
                  <Folder v-else class="size-4" aria-hidden="true" />
                </span>
                <span class="min-w-0 flex-1">
                  <span class="block truncate text-[13px] font-medium text-ink">输出文件脱敏明细</span>
                  <span class="block text-[11px] text-faint">共 {{ group.files.length }} 个文件含保护列，点击{{ outputPrivacyOpen ? '收起' : '打开' }}</span>
                </span>
                <ChevronRight class="size-4 shrink-0 text-faint transition-transform" :class="{ 'rotate-90 text-ink': outputPrivacyOpen }" aria-hidden="true" />
              </button>
              <div v-if="outputPrivacyOpen" class="space-y-2 border-t border-line bg-paper/35 p-2.5">
                <label
                  v-if="group.files.length > OUTPUT_FOLDER_THRESHOLD"
                  class="group/search flex h-8 w-full cursor-text items-center gap-2 rounded-lg border border-line/90 bg-white px-2.5 transition hover:border-ink/20 focus-within:border-ink/35 focus-within:shadow-[0_0_0_3px_rgb(11_11_12/0.045)]"
                >
                  <Search class="size-3.5 shrink-0 text-faint transition-colors group-focus-within/search:text-ink/70" aria-hidden="true" />
                  <input
                    v-model="outputPrivacyQuery"
                    type="text"
                    class="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none placeholder:text-faint"
                    :placeholder="`搜索 ${group.files.length} 个文件…`"
                    aria-label="筛选输出脱敏文件"
                    @keydown.esc.stop="outputPrivacyQuery = ''"
                  />
                  <span
                    v-if="outputPrivacyQuery.trim()"
                    class="shrink-0 rounded-md px-1.5 py-0.5 text-[11px] font-medium leading-none tabular-nums"
                    :class="filteredOutputPrivacyFiles(group.files).length ? 'bg-black/[0.05] text-mute' : 'bg-error/10 text-error'"
                  >{{ filteredOutputPrivacyFiles(group.files).length }}/{{ group.files.length }}</span>
                  <button
                    v-if="outputPrivacyQuery"
                    type="button"
                    class="flex size-5 shrink-0 items-center justify-center rounded-md text-faint transition hover:bg-black/[0.06] hover:text-ink"
                    aria-label="清空筛选"
                    @click.prevent="outputPrivacyQuery = ''"
                  >
                    <X class="size-3" />
                  </button>
                </label>
                <div class="max-h-72 overflow-y-auto">
                  <PrivacyFiles :files="filteredOutputPrivacyFiles(group.files)" />
                </div>
              </div>
            </div>
            <PrivacyFiles v-else :files="group.files" />
          </div>
        </template>
      </section>

      <section class="grid gap-2.5" aria-label="模型脱敏">
        <div class="flex items-center justify-between gap-2 px-0.5">
          <h4 class="text-[13px] font-medium leading-7 text-ink">模型脱敏</h4>
          <button v-if="hasDetail" type="button" class="flex shrink-0 items-center gap-0.5 text-xs leading-7 text-mute transition hover:text-ink" @click="showSends = firstTab">
            明细<ChevronRight class="size-3.5" />
          </button>
        </div>
        <div v-if="overview.enabled === false" class="flex items-center gap-2 rounded-xl bg-paper px-3 py-2.5 text-[13px] leading-5 text-mute" data-testid="model-privacy-off">
          <ShieldOff class="size-4 shrink-0" aria-hidden="true" />脱敏已关闭，发给模型的内容不做脱敏和拦截
        </div>
        <template v-if="overview.enabled !== false || overview.totals.requests > 0 || overview.totals.blocked > 0">
          <div v-if="sendStatus" class="flex items-start gap-2 rounded-xl px-3 py-2.5 text-[13px] leading-5" :class="sendStatus.error ? 'bg-error/5 text-error' : 'bg-paper text-ink'" :role="sendStatus.error ? 'alert' : 'status'" data-testid="privacy-status">
            <ShieldAlert v-if="sendStatus.error" class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <ShieldCheck v-else class="mt-0.5 size-4 shrink-0 text-[#318b76]" aria-hidden="true" />
            <span class="min-w-0 break-words">{{ sendStatus.text }}</span>
          </div>
          <dl class="grid grid-cols-3 gap-2">
            <div v-for="item in sendNumbers" :key="item.label" class="min-w-0 rounded-xl border border-line px-3 py-2.5">
              <dd class="text-xl font-medium tabular-nums tracking-tight" :class="item.warn ? 'text-error' : ''">{{ formatCount(item.value) }}</dd>
              <dt class="mt-0.5 text-[11px] text-faint">{{ item.label }}</dt>
            </div>
          </dl>
        </template>
      </section>
    </template>
    <PrivacySendsDialog v-if="showSends && detail" :conversation-id="detail.id" :tab="showSends" @close="showSends = false" />
  </section>
</template>
