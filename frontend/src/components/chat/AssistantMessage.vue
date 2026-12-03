<script setup lang="ts">
/**
 * 助手消息：阶段回复与折叠的处理记录按发生顺序穿插，最后展示回答和交付结果。
 */
import { ArrowRight, ArrowUp, Check, ChevronDown, ChevronUp, CircleAlert, CircleHelp, Code, Copy, Download, Eye, FileArchive, Sheet, LoaderCircle, Search, Table2 } from '@lucide/vue'
import { computed, onBeforeUnmount, ref } from 'vue'

import { fileApi } from '@/api'
import { errorText } from '@/api/http'
import type { FileInfo, TableBrief } from '@/api/types'
import Mascot from '@/components/brand/Mascot.vue'
import StepSpinner from './StepSpinner.vue'
import MarkdownView from '@/components/common/MarkdownView.vue'
import RecipeProgressCard from '@/components/recipe/RecipeProgressCard.vue'
import { assistantDisplayBlocks, groupAssistantBlocks, type AssistantDisplayGroup, type AssistantStage } from '@/composables/assistantTimeline'
import { processGroupCategories, processGroupHeader } from '@/composables/assistantProcessPresentation'
import type { UiMessage } from '@/composables/chatModel'
import { fileKindLabel, isArchiveFile, standaloneFiles } from '@/composables/filePresentation'
import { executionNotice } from '@/composables/executionStatus'
import { missingLLMKeyPresentation } from '@/composables/llmErrorPresentation'
import { copyMarkdown } from '@/composables/markdown'
import { messageMarkdown, PLAN_STATUS_LABELS, recipeAttempts, recipeFailure, recipeOutcomeSummary } from '@/composables/messagePresentation'
import { recipeViewReply } from '@/composables/recipeViewPresentation'
import { recipeDeliveries } from '@/composables/recipeDeliveries'
import { showsPrivacyReport } from '@/composables/privacyPresentation'
import { auditLine } from '@/composables/thinkingPresentation'
import { userFacingSummary, userFacingText } from '@/composables/timelinePresentation'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { useProgressiveReply } from '@/composables/useProgressiveReply'
import { replyClockTime, useReplyTimer } from '@/composables/useReplyTimer'

import PrivacyReportCard from './PrivacyReportCard.vue'
import RecipeStageDetails from './RecipeStageDetails.vue'
import RecipeViewCard from './RecipeViewCard.vue'
import TimelineList from './TimelineList.vue'
import ExecutionStatusNotice from './ExecutionStatusNotice.vue'

const props = defineProps<{ message: UiMessage; files?: FileInfo[]; tables?: TableBrief[]; customerId?: string | null; conversationId?: string | null; mascot?: string | null; answersDisabled?: boolean; answersClosed?: boolean }>()
const emit = defineEmits<{ answer: [text: string]; previewFile: [file: FileInfo]; refresh: [] }>()
const toast = useToast()
const auth = useAuthStore()
const { label: replyTime } = useReplyTimer(() => props.message)
const finishedTime = computed(() => replyClockTime(props.message))
const openingFile = ref<string | null>(null)

async function previewFile(fileId: string) {
  if (openingFile.value) return
  openingFile.value = fileId
  try {
    emit('previewFile', await fileApi.get(fileId))
  } catch (error) {
    toast.error(errorText(error))
  } finally {
    openingFile.value = null
  }
}
const copying = ref(false)
const copied = ref<'formatted' | 'markdown' | null>(null)
let copiedTimer = 0
const blocks = computed(() => assistantDisplayBlocks(props.message))
const groups = computed(() => groupAssistantBlocks(blocks.value).flatMap((group): AssistantDisplayGroup[] =>
  group.kind === 'process' ? processGroupCategories(group) : [group]))
const processHeaders = computed(() => new Map(groups.value.flatMap((group) =>
  group.kind === 'process' ? [[group.key, processGroupHeader(group)] as const] : [])))
const stages = computed(() => blocks.value.flatMap((block) => block.kind === 'process' ? [block.stage] : []))
const fileContext = computed(() => ({ files: props.files, tables: props.tables }))
const missingKeyError = computed(() => missingLLMKeyPresentation(props.message))
const markdown = computed(() => missingKeyError.value?.duplicateContent ? missingKeyError.value.text
  : messageMarkdown(props.message, stages.value.map((stage) => ({ title: stage.title, summary: stageSummary(stage) })), fileContext.value))
const attempts = computed(() => recipeAttempts(props.message))
const workflows = computed(() => recipeDeliveries(props.message))
const recipeViews = computed(() => workflows.value.views)
const deliveries = computed(() => workflows.value.deliveries)
const fallbackReply = computed(() => {
  if (missingKeyError.value?.duplicateContent) return ''
  if (blocks.value.some((block) => block.kind === 'text' && block.text.trim())) return ''
  const content = recipeViewReply(props.message)
  return content.trim() ? content : recipeOutcomeSummary(props.message)
})
const stopped = computed(() => executionNotice(props.message))
// 已停止时后端会在正文末尾补一句「（已停止）」，下面的状态提示已经说了，正文里不再重复。
const STOP_MARK = /\s*[（(]已停止[）)]\s*$/
const replyGroups = computed<AssistantDisplayGroup[]>(() => {
  const all: AssistantDisplayGroup[] = [
    ...groups.value,
    ...(fallbackReply.value ? [{ kind: 'text' as const, key: `${props.message.key}_fallback`, text: fallbackReply.value, closed: !props.message.streaming }] : []),
  ]
  if (!stopped.value) return all
  return all.flatMap((group): AssistantDisplayGroup[] => {
    if (group.kind !== 'text') return [group]
    const text = group.text.replace(STOP_MARK, '')
    return text.trim() ? [{ ...group, text }] : []
  })
})
// Previously received text is immediate; only newly streamed text reveals progressively.
const { groups: displayGroups, pending: revealing } = useProgressiveReply(
  () => replyGroups.value,
  (props.message.streaming || props.message.id == null) && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
  { initialVisible: props.message.id != null, immediateRevision: () => props.message.replayRevision },
)
function isFollowedByProcess(index: number): boolean {
  return displayGroups.value.slice(index + 1).find((group) =>
    group.kind === 'process' || (group.kind === 'text' && !!group.text.trim()),
  )?.kind === 'process'
}
const typing = computed(() => props.message.streaming || revealing.value)
// 一步结束、下一步还没出现的空档：最后一行步骤保持「进行中」（图标转、标题流动渐变），不再另起一行「正在思考」，避免行来回跳。
const busy = computed(() => props.message.streaming && !revealing.value && !props.message.privacyRunning)
const lingeringKey = computed(() => {
  if (!busy.value) return ''
  const last = displayGroups.value.at(-1)
  return last?.kind === 'process' && processHeaders.value.get(last.key)?.status !== 'running' ? last.key : ''
})
function stepActive(key: string): boolean {
  return processHeaders.value.get(key)?.status === 'running' || key === lingeringKey.value
}
const activity = computed(() => {
  if (!busy.value) return ''
  const loading = displayGroups.value.some((group) => group.kind === 'process'
    ? processHeaders.value.get(group.key)?.status === 'running'
    : !group.closed && !!group.text.trim())
  if (loading) return ''
  const note = props.message.activity?.trim()        // 有具体说明（比如正在清理后台操作）时仍然显示
  if (note) return note
  return lingeringKey.value ? '' : '正在思考'
})
const audit = computed(() => auditLine(props.message.audit))
const errorMessage = computed(() => missingKeyError.value?.text ?? userFacingText(props.message.error, '处理遇到问题，请稍后重试。', 400))
const showError = computed(() => !!missingKeyError.value || !!props.message.error && (!stopped.value || props.message.error.includes('设置') || props.message.error.includes('API Key')))

function stageSummary(stage: AssistantStage): string {
  const summaries = [userFacingSummary(stage.summary, '', 1600)]
  for (const attempt of stage.attempts) {
    const failure = recipeFailure(attempt.progress)
    if (failure) summaries.push(userFacingText(failure.summary, '这次尝试未完成，需要调整处理方式。', 400))
    else if (attempt.progress.status === 'done') summaries.push(userFacingText(attempt.progress.runSummary, '本次处理已完成。', 800))
  }
  return [...new Set(summaries.filter(Boolean))].join('\n\n')
}

async function copyReply(format: 'formatted' | 'markdown') {
  if (copying.value) return
  copying.value = true
  try {
    await copyMarkdown(markdown.value, format)
    copied.value = format
    window.clearTimeout(copiedTimer)
    copiedTimer = window.setTimeout(() => { copied.value = null }, 2000)
    toast.success(format === 'formatted' ? '已复制带格式的回复' : '已复制 Markdown 源文')
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '复制失败，请重试')
  } finally {
    copying.value = false
  }
}

const runningTool = computed(() => [...props.message.timeline].reverse().find((t) => t.kind === 'tool' && t.status === 'running'))
const mood = computed(() => {
  if (typing.value) return runningTool.value ? 'working' : 'thinking'
  const latest = attempts.value.at(-1)
  return props.message.error || stopped.value || (latest && recipeFailure(latest.progress)) ? 'idle' : 'happy'
})

// 回复表格统一由正文 Markdown 展示，计算数据可在执行明细中查看。
const COLLAPSED_FILE_LIMIT = 5
const fileCards = computed(() => standaloneFiles(props.message, fileContext.value))
const filesExpanded = ref(false)
const fileFilter = ref('')
const downloadingZip = ref(false)
const isCollapsibleFileList = computed(() => fileCards.value.length > COLLAPSED_FILE_LIMIT + 1)
const filteredFileCards = computed(() => {
  const query = fileFilter.value.trim().toLowerCase()
  if (!query) return fileCards.value
  return fileCards.value.filter((file) => file.filename.toLowerCase().includes(query))
})
const visibleFileCards = computed(() => {
  if (!isCollapsibleFileList.value || filesExpanded.value || fileFilter.value.trim()) return filteredFileCards.value
  return filteredFileCards.value.slice(0, COLLAPSED_FILE_LIMIT)
})
async function downloadAllFiles() {
  if (downloadingZip.value || fileCards.value.length < 2) return
  downloadingZip.value = true
  try {
    await fileApi.downloadZip(fileCards.value.map((file) => file.file_id))
  } catch (error) {
    toast.error(errorText(error))
  } finally {
    downloadingZip.value = false
  }
}
const questions = computed(() => props.message.artifacts.flatMap((a) => (a.kind === 'clarify' ? [a] : [])))
const answerDrafts = ref<Record<string, string>>({})
const answersLocked = computed(() => typing.value || props.answersDisabled || props.answersClosed)

function submitAnswer(key: string) {
  const answer = answerDrafts.value[key]?.trim()
  if (answersLocked.value || !answer) return
  emit('answer', answer)
  answerDrafts.value[key] = ''
}

function onAnswerKeydown(event: KeyboardEvent, key: string) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  submitAnswer(key)
}

onBeforeUnmount(() => {
  window.clearTimeout(copiedTimer)
})
</script>

<template>
  <div class="assistant-message group/message relative min-h-12">
    <div class="absolute right-full top-0 mr-4 size-12">
      <Mascot :variant="mascot ?? 'blob'" :size="48" :mood="mood" :shadow="false" :track="false" />
    </div>
    <!-- 用时压在首行文字上方，不占位，首行文字仍和头像中心对齐。 -->
    <p v-if="replyTime" class="pointer-events-none absolute left-0 top-0 text-[11px] leading-3 text-faint tabular-nums" data-testid="reply-timer">{{ replyTime }}</p>
    <div class="assistant-content w-full min-w-0 space-y-3" :class="{ 'has-reply-timer': !!replyTime }">
      <!-- 每轮对话先脱敏再交给模型：脱敏结果永远是回复的第一块内容。 -->
      <PrivacyReportCard v-if="(message.privacy && showsPrivacyReport(message.privacy)) || (!message.privacy && message.privacyRunning)" class="assistant-privacy" :report="message.privacy" :running="message.privacyRunning" />
      <!-- 按发生顺序只合并相邻同类步骤，正文保持原位。 -->
      <template v-for="(group, index) in displayGroups" :key="group.key">
        <section v-if="group.kind === 'process'" class="assistant-stage space-y-2" :class="{ 'assistant-stage--before-process': isFollowedByProcess(index) }" :aria-label="processHeaders.get(group.key)?.title" :data-stage="group.stages[0]?.number">
          <details class="assistant-process group/process">
            <summary class="flex w-fit max-w-full cursor-pointer list-none items-start gap-1.5 rounded py-1 text-[15px] leading-6 text-mute transition hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink [&::-webkit-details-marker]:hidden" :title="processHeaders.get(group.key)?.title">
              <StepSpinner v-if="stepActive(group.key)" class="mt-1" />
              <StepSpinner v-else class="mt-1" :state="processHeaders.get(group.key)?.status === 'error' ? 'error' : 'done'" />
              <span class="min-w-0 break-words [overflow-wrap:anywhere]" :class="{ 'process-title-running': stepActive(group.key), 'text-error': processHeaders.get(group.key)?.status === 'error' && !stepActive(group.key) }" aria-live="polite" aria-atomic="true">{{ processHeaders.get(group.key)?.title }}</span>
              <span v-if="processHeaders.get(group.key)?.status && !['running', 'done'].includes(processHeaders.get(group.key)!.status)" class="shrink-0 text-[11px]" :class="processHeaders.get(group.key)?.status === 'error' ? 'text-error' : 'text-faint'">{{ PLAN_STATUS_LABELS[processHeaders.get(group.key)!.status] }}</span>
            </summary>
            <div class="mb-3 ml-[7px] mt-2 space-y-3 border-l-2 border-[#e2e2e7] py-1 pl-3.5">
              <div v-for="(stage, index) in group.stages" :key="stage.key" class="space-y-2" :class="{ 'border-t border-line pt-3': index > 0 }">
                <TimelineList v-if="stage.plan || stage.items.some((item) => item.kind !== 'thinking')" :items="stage.plan ? [stage.plan, ...stage.items] : stage.items" :parent-title="processHeaders.get(group.key)?.title" />
                <RecipeStageDetails v-for="attempt in stage.attempts" :key="attempt.key" :progress="attempt.progress" />
                <MarkdownView v-if="userFacingSummary(stage.summary)" :source="userFacingSummary(stage.summary)" class="!text-xs !leading-5 text-mute" />
              </div>
            </div>
          </details>
        </section>
        <MarkdownView v-else-if="group.text" :source="group.text" :streaming="!group.closed && typing" stable />
      </template>

      <!-- 正文和处理模块都没有展示加载状态时，才显示独立的思考提示。 -->
      <div v-if="activity" class="assistant-activity flex items-start gap-1.5 py-1 text-[15px] leading-6 text-mute" role="status" aria-live="polite" data-testid="activity">
        <StepSpinner class="mt-1" />
        <span class="process-title-running min-w-0 flex-1 break-words [overflow-wrap:anywhere]">{{ activity }}…</span>
      </div>

      <!-- 思考模式：回答发出前对照执行结果核对的结果，放在回答下面；等回答显示完再出现。 -->
      <p v-if="!typing && audit" class="flex items-start gap-1.5 text-xs leading-5" :class="audit.tone === 'warn' ? 'text-[#9a6b00]' : 'text-mute'" data-testid="audit-line">
        <CircleAlert v-if="audit.tone === 'warn'" class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
        <CircleHelp v-else-if="audit.tone === 'skip'" class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
        <Check v-else class="mt-0.5 size-3.5 shrink-0 text-success" aria-hidden="true" />
        <span class="min-w-0 break-words [overflow-wrap:anywhere]">{{ audit.text }}</span>
      </p>

      <!-- 文件和流程结果等回复接收和渐进展示都完成后再显示。 -->
      <template v-if="!typing">
        <RecipeViewCard v-for="artifact in recipeViews" :key="artifact.key" :view="artifact.view" :files="files" :customer-id="customerId" :conversation-id="conversationId" @refresh="emit('refresh')" />
        <RecipeProgressCard v-for="attempt in deliveries" :key="attempt.key" :progress="attempt.progress" :files="files" :customer-id="customerId" :conversation-id="conversationId" @preview-file="(file) => emit('previewFile', file)" @refresh="emit('refresh')" />

        <div v-if="fileCards.length >= 2" class="card-soft flex flex-wrap items-center gap-2.5 px-3.5 py-2.5" data-testid="file-delivery-batch">
          <div class="flex min-w-0 flex-1 items-center gap-2 text-[13.5px] font-medium text-ink">
            <FileArchive class="size-4 shrink-0 text-[#4a4743]" aria-hidden="true" />
            <span>共 {{ fileCards.length }} 个交付文件</span>
          </div>
          <div class="flex shrink-0 items-center gap-1.5">
            <button
              v-if="isCollapsibleFileList"
              type="button"
              class="btn-line h-7 gap-1 rounded-lg px-2.5 py-0 text-xs"
              @click="filesExpanded = !filesExpanded"
            >
              <ChevronUp v-if="filesExpanded" class="size-3.5" /><ChevronDown v-else class="size-3.5" />
              {{ filesExpanded ? '收起列表' : `展开全部 (${fileCards.length})` }}
            </button>
            <button
              type="button"
              class="btn-ink h-7 gap-1 rounded-lg px-2.5 py-0 text-xs"
              :disabled="downloadingZip"
              @click="downloadAllFiles"
            >
              <LoaderCircle v-if="downloadingZip" class="size-3.5 animate-spin" /><Download v-else class="size-3.5" />
              {{ downloadingZip ? '打包中…' : '打包下载全部 (.zip)' }}
            </button>
          </div>
          <div v-if="filesExpanded && fileCards.length > 15" class="relative mt-0.5 w-full">
            <Search class="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-faint" aria-hidden="true" />
            <input
              v-model="fileFilter"
              type="text"
              class="input input-sm w-full rounded-lg pl-8 text-xs"
              placeholder="按文件名筛选…"
              aria-label="筛选交付文件"
            />
          </div>
        </div>

        <div v-for="file in visibleFileCards" :key="`file-${file.file_id}`" class="card-soft min-w-0 space-y-2.5 px-3.5 py-3" data-testid="file-delivery">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
            <div class="flex min-w-0 flex-1 basis-48 items-center gap-2">
              <FileArchive v-if="isArchiveFile(file)" class="size-[18px] shrink-0 text-[#4a4743]" aria-hidden="true" />
              <Sheet v-else class="size-[18px] shrink-0 text-[#4a4743]" aria-hidden="true" />
              <div class="min-w-0 truncate text-[15px] font-semibold leading-6" :title="file.filename">{{ file.filename }}</div>
              <span v-if="isArchiveFile(file) && file.entry_count != null" class="tag shrink-0 whitespace-nowrap">含 {{ file.entry_count }} 个文件</span>
              <span v-else-if="file.kind !== 'output' && fileKindLabel(file.kind)" class="tag shrink-0 whitespace-nowrap">{{ fileKindLabel(file.kind) }}</span>
            </div>
            <div class="ml-auto flex shrink-0 items-center gap-1.5">
              <button v-if="!isArchiveFile(file)" type="button" class="btn-line h-7 gap-1 rounded-lg px-2.5 py-0 text-xs focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40" :disabled="!!openingFile" :aria-label="`查看 ${file.filename}`" @click="previewFile(file.file_id)"><LoaderCircle v-if="openingFile === file.file_id" class="size-3.5 animate-spin" /><Eye v-else class="size-3.5" />查看</button>
              <a :href="file.download_url" class="btn-ink h-7 gap-1 rounded-lg px-2.5 py-0 text-xs focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40" :aria-label="`下载 ${file.filename}`"><Download class="size-3.5" />下载</a>
            </div>
          </div>
          <ul v-if="file.sheets?.length" class="flex min-w-0 flex-wrap gap-1.5" aria-label="工作表">
            <li v-for="sheet in file.sheets" :key="sheet.sheet" class="inline-flex min-w-0 max-w-full items-start gap-1.5 rounded-md border border-line/70 bg-paper/60 px-2 py-0.5 text-[11px] leading-5 text-mute">
              <Table2 class="mt-1 size-3 shrink-0 text-[#4a4743]" aria-hidden="true" />
              <span class="min-w-0 break-words [overflow-wrap:anywhere]">{{ sheet.sheet }}</span>
            </li>
          </ul>
        </div>
        <button
          v-if="isCollapsibleFileList && !filesExpanded && !fileFilter.trim()"
          type="button"
          class="btn-line w-full justify-center gap-1.5 py-2 text-xs text-mute hover:text-ink"
          @click="filesExpanded = true"
        >
          <ChevronDown class="size-3.5" />展开其余 {{ fileCards.length - COLLAPSED_FILE_LIMIT }} 个文件
        </button>
      </template>
      <template v-if="!typing">
        <section
          v-for="a in questions"
          :key="`b${a.key}`"
          class="overflow-hidden rounded-2xl border transition"
          :class="answersClosed
            ? 'border-line/80 bg-paper/45'
            : 'border-line bg-white shadow-[0_2px_12px_-4px_rgba(34,34,66,0.06)]'"
        >
          <div class="flex items-start gap-3 px-4 py-3.5 sm:px-5 sm:py-4">
            <h3
              class="min-w-0 flex-1 whitespace-pre-line break-words text-[14.5px] font-medium leading-6 [overflow-wrap:anywhere]"
              :class="answersClosed ? 'text-ink/75' : 'text-ink'"
            >
              {{ a.question }}
            </h3>
            <span
              v-if="answersClosed"
              class="mt-0.5 shrink-0 rounded-full bg-black/[0.05] px-2 py-0.5 text-[11px] text-faint"
            >已结束</span>
            <span
              v-else-if="answersDisabled"
              class="mt-0.5 shrink-0 text-[11px] text-faint"
            >处理中</span>
          </div>

          <ol
            v-if="a.options.length"
            class="divide-y divide-line/70 border-t border-line/70"
            :aria-label="a.question"
          >
            <li v-for="(opt, index) in a.options" :key="opt">
              <button
                type="button"
                class="group/option flex w-full items-center gap-3 px-4 text-left transition focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ink/40 sm:px-5"
                :class="answersClosed
                  ? 'cursor-default py-2.5 text-[13px] leading-5 text-mute'
                  : 'py-3 text-[13.5px] leading-5 text-ink/90 enabled:hover:bg-paper/75 enabled:hover:text-ink disabled:cursor-not-allowed disabled:opacity-50'"
                :disabled="answersLocked"
                @click="emit('answer', opt)"
              >
                <span
                  aria-hidden="true"
                  class="w-4 shrink-0 font-mono text-[11px] tabular-nums transition-colors"
                  :class="answersClosed
                    ? 'text-faint'
                    : a.recommended === index
                      ? 'font-medium text-ink/70 group-hover/option:text-ink'
                      : 'text-faint group-hover/option:text-ink'"
                >{{ index + 1 }}</span>
                <span
                  class="min-w-0 flex-1 break-words [overflow-wrap:anywhere]"
                  :class="!answersClosed && a.recommended === index ? 'font-medium text-ink' : ''"
                >{{ opt }}</span>
                <span
                  v-if="a.recommended === index"
                  class="shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium leading-none"
                  :class="answersClosed ? 'bg-black/[0.05] text-faint' : 'bg-[#6265DC]/[0.09] text-[#5658cc]'"
                >推荐</span>
                <ArrowRight
                  v-if="!answersClosed"
                  aria-hidden="true"
                  class="size-3.5 shrink-0 -translate-x-0.5 text-faint opacity-0 transition group-hover/option:translate-x-0 group-hover/option:text-ink group-hover/option:opacity-100 group-focus-visible/option:translate-x-0 group-focus-visible/option:opacity-100"
                />
              </button>
            </li>
          </ol>

          <form
            v-if="!answersClosed"
            class="flex items-center gap-2.5 border-t border-line/70 bg-paper/35 px-4 py-2.5 sm:px-5"
            @submit.prevent="submitAnswer(a.key)"
          >
            <input
              v-model="answerDrafts[a.key]"
              type="text"
              class="min-w-0 flex-1 bg-transparent py-1 text-[13.5px] text-ink outline-none placeholder:text-faint disabled:cursor-not-allowed disabled:opacity-50"
              placeholder="或直接输入其他说明…"
              aria-label="自定义回答"
              :disabled="answersLocked"
              @keydown="onAnswerKeydown($event, a.key)"
            />
            <button
              type="submit"
              class="flex size-7 shrink-0 items-center justify-center rounded-full bg-ink text-white transition hover:bg-black/80 disabled:cursor-not-allowed disabled:bg-black/[0.08] disabled:text-faint"
              title="发送"
              aria-label="发送回答"
              :disabled="answersLocked || !answerDrafts[a.key]?.trim()"
            >
              <ArrowUp class="size-3.5" />
            </button>
          </form>
        </section>
      </template>

      <ExecutionStatusNotice v-if="!typing && !showError" class="assistant-status" :message="message" compact />

      <div v-if="!typing && showError" class="flex gap-2 rounded-xl bg-error/5 px-3.5 py-2.5 text-[13px] text-error">
        <CircleAlert class="mt-0.5 size-4 shrink-0" />
        <span>
          {{ errorMessage }}
          <RouterLink v-if="(missingKeyError || message.error?.includes('API Key') || message.error?.includes('设置')) && auth.user?.role === 'admin'" :to="{ name: 'admin-models' }" class="ml-1 font-medium underline">去配置模型</RouterLink>
        </span>
      </div>

      <div v-if="!typing && markdown" class="assistant-actions pointer-events-none -mt-1.5 flex items-center gap-1 opacity-0 transition-opacity group-hover/message:pointer-events-auto group-hover/message:opacity-100 group-focus-within/message:pointer-events-auto group-focus-within/message:opacity-100">
        <button type="button" class="icon-btn -ml-2 !size-7 disabled:opacity-50" :disabled="copying" aria-label="复制带格式的回复" title="复制带格式的回复，含阶段回复、回答、正文表格和文件链接，可粘贴到支持富文本的编辑器" @click="copyReply('formatted')">
          <Check v-if="copied === 'formatted'" class="size-4 text-success" /><Copy v-else class="size-4" />
        </button>
        <button type="button" class="icon-btn !size-7 disabled:opacity-50" :disabled="copying" aria-label="复制 Markdown" title="复制原生 Markdown，保留标题、列表和表格语法" @click="copyReply('markdown')">
          <Check v-if="copied === 'markdown'" class="size-4 text-success" /><Code v-else class="size-4" />
        </button>
        <time v-if="finishedTime" class="ml-1.5 text-[11px] tabular-nums text-faint" data-testid="reply-finished-time">{{ finishedTime }}</time>
      </div>
    </div>
  </div>
</template>

<style scoped>
.assistant-message {
  --assistant-avatar-size: 3rem;
}

/* 首行文字中心与头像中心对齐；多行内容的后续行自然向下排。 */
.assistant-content > .assistant-activity:first-child,
.assistant-content > .assistant-privacy:first-child,
.assistant-content > :deep(.assistant-status:first-child),
.assistant-stage:first-child > .assistant-process > summary,
.assistant-content > :deep(.prose-sm:first-child) {
  padding-top: max(0px, calc((var(--assistant-avatar-size) - 1lh) / 2));
}

/* 报错条、文件卡、提问卡等块级首元素在顶部有耗时标签时避开绝对定位的用时，避免文字重叠 */
.assistant-content.has-reply-timer > :deep(:first-child:not(.assistant-activity):not(.assistant-privacy):not(.assistant-status):not(.assistant-stage):not(.prose-sm)) {
  margin-top: 1.125rem;
}

.assistant-content > :deep(.prose-sm:first-child > :is(ul, ol):first-child > li:first-child),
.assistant-content > :deep(.prose-sm:first-child > :is(ul, ol):first-child > li:first-child > p:first-child),
.assistant-content > :deep(.prose-sm:first-child > blockquote:first-child > :first-child),
.assistant-content > :deep(.prose-sm:first-child > .markdown-block:first-child > :is(ul, ol):first-child > li:first-child),
.assistant-content > :deep(.prose-sm:first-child > .markdown-block:first-child > :is(ul, ol):first-child > li:first-child > p:first-child),
.assistant-content > :deep(.prose-sm:first-child > .markdown-block:first-child > blockquote:first-child > :first-child) {
  margin-top: 0;
}

.assistant-content.space-y-3 > .assistant-stage--before-process {
  margin-block-end: 0.25rem;
}

/* 展开的步骤用竖线接到下一步，像时间线；收起时不画线 */
.assistant-stage {
  position: relative;
}

.assistant-stage--before-process:has(> .assistant-process[open])::after {
  content: '';
  position: absolute;
  top: 1.75rem;
  bottom: -1rem;
  left: 7px;
  width: 2px;
  border-radius: 1px;
  background: #e2e2e7;
  pointer-events: none;
}

.process-title-running {
  display: inline-block;
  background-image: linear-gradient(90deg, var(--color-faint) 30%, var(--color-mute) 50%, var(--color-faint) 70%);
  background-size: 300% 100%;
  background-repeat: no-repeat;
  background-clip: text;
  -webkit-background-clip: text;
  -webkit-text-fill-color: transparent;
  animation: process-shimmer 1.4s linear infinite;
}

@keyframes process-shimmer {
  /* With an oversized background, decreasing its position moves the highlight right. */
  from { background-position: 100% 0; }
  to { background-position: 0% 0; }
}

@media (prefers-reduced-motion: reduce) {
  .process-title-running {
    animation: none;
    background: none;
    -webkit-text-fill-color: currentColor;
  }
}
</style>

