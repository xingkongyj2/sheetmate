<script setup lang="ts">
/** 客户/会话资源与单次回答的处理流程；表名按来源工作区定位。 */
import { Download, Eye, FileArchive, FileCheck2, LoaderCircle, Sheet, Maximize2, SquareArrowOutUpRight, Trash2 } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { conversationApi, fileApi } from '@/api'
import { errorText } from '@/api/http'
import type { ConversationDetail, FileInfo, RecipeBrief, RecipeFlowData, TableBrief } from '@/api/types'
import WorkspaceEmptyIcon from '@/components/brand/WorkspaceEmptyIcon.vue'
import OutputFolderCard, { type OutputFolderFile } from '@/components/common/OutputFolderCard.vue'
import RecipeFlow from '@/components/recipe/RecipeFlow.vue'
import type { RecipeProgress, UiMessage } from '@/composables/chatModel'
import { groupOutputFiles } from '@/composables/deliveryFiles'
import { executionFileGroups, executionRecipeSections, executionTableKey, executionTables } from '@/composables/executionPresentation'
import { isArchiveFile } from '@/composables/filePresentation'
import { progressFlow } from '@/composables/recipeFlow'
import { useConfirm } from '@/composables/useConfirm'
import { usePrivacyStatus } from '@/composables/usePrivacyStatus'
import { useToast } from '@/composables/useToast'
import ExecutionPrivacy from './ExecutionPrivacy.vue'
import PrivacyStatusIcon from './PrivacyStatusIcon.vue'
import ExecutionUsage from './ExecutionUsage.vue'

type Tab = 'recipes' | 'files' | 'data' | 'usage' | 'privacy'
const props = withDefaults(defineProps<{
  detail: ConversationDetail | null
  message: UiMessage | null
  messages?: UiMessage[]
  refreshingUsage?: boolean
  busy?: boolean
  activeTab?: Tab
  width: number
}>(), { activeTab: 'recipes', messages: () => [], refreshingUsage: false, busy: false })
const emit = defineEmits<{
  close: []; openTable: [table: TableBrief]; openFile: [file: FileInfo]; refresh: []
  'update:activeTab': [tab: Tab]
  'update:width': [width: number]
}>()
const { confirmDelete } = useConfirm()
const toast = useToast()
const downloadingGroup = ref<string | null>(null)
const clearingTables = ref(false)
const taskRunning = computed(() => Boolean(props.busy || props.detail?.running))
async function downloadGroupZip(groupKey: string, files: FileInfo[]) {
  if (downloadingGroup.value || files.length < 2) return
  downloadingGroup.value = groupKey
  try {
    await fileApi.downloadZip(files.map((file) => file.file_id))
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    downloadingGroup.value = null
  }
}
const tab = computed({ get: () => props.activeTab, set: (value: Tab) => emit('update:activeTab', value) })
const tabs = [
  { key: 'recipes', label: '流程' }, { key: 'files', label: '文件' },
  { key: 'data', label: '数据' }, { key: 'usage', label: '消耗' }, { key: 'privacy', label: '脱敏' },
] as const
const progresses = computed(() => (props.message?.artifacts ?? []).flatMap((artifact) => artifact.kind === 'recipe' ? [artifact.progress] : []))
const recipeSections = computed(() => executionRecipeSections(props.detail?.recipes ?? [], progresses.value))
const tables = computed(() => executionTables(props.detail?.tables ?? []))
const fileGroups = computed(() => executionFileGroups(props.detail?.files ?? []).filter((group) => group.files.length))
const fileEntriesByGroup = computed(() => {
  const map = new Map<string, ReturnType<typeof groupOutputFiles<FileInfo>>>()
  for (const group of fileGroups.value) {
    map.set(
      group.key,
      group.key === 'output'
        ? groupOutputFiles(group.files)
        : group.files.map((file) => ({ kind: 'file' as const, key: file.file_id, file })),
    )
  }
  return map
})
const filesById = computed(() => new Map((props.detail?.files ?? []).map((file) => [file.file_id, file])))
// 每个表格文件有没有做过脱敏识别：打开「文件」tab 时才取，文件夹内的文件在打开文件夹时按需懒加载
const privacy = usePrivacyStatus(() => (tab.value === 'files'
  ? [...fileEntriesByGroup.value.values()].flatMap((entries) => entries.flatMap((entry) => (entry.kind === 'file' ? [entry.file.file_id] : [])))
  : []))
const emptyState = computed<{ kind: 'recipes' | 'files' | 'data'; text: string } | null>(() => {
  if (tab.value === 'recipes' && !recipeSections.value.saved.length && !recipeSections.value.progresses.length) {
    return { kind: 'recipes', text: '暂无已保存的流程' }
  }
  if (tab.value === 'files' && !fileGroups.value.length) return { kind: 'files', text: '还没有文件' }
  if (tab.value === 'data' && !tables.value.length) return { kind: 'data', text: '暂无中间数据' }
  return null
})
const viewportWidth = ref(window.innerWidth)
const resizing = ref(false)
const maxWidth = computed(() => Math.min(600, viewportWidth.value))
const minWidth = computed(() => Math.min(280, maxWidth.value))
const panelWidth = computed(() => clampWidth(props.width))
let finishResize: (() => void) | undefined

function clampWidth(width: number) {
  return Math.min(maxWidth.value, Math.max(minWidth.value, Math.round(width)))
}
function setWidth(width: number) {
  emit('update:width', clampWidth(width))
}
function startResize(event: PointerEvent) {
  if (event.button !== 0 || !event.isPrimary || minWidth.value === maxWidth.value) return
  event.preventDefault()
  finishResize?.()
  const handle = event.currentTarget as HTMLElement
  const pointerId = event.pointerId
  const startX = event.clientX
  const startWidth = panelWidth.value
  const root = document.documentElement
  const previousCursor = root.style.cursor
  const previousSelection = root.style.userSelect
  handle.focus()
  resizing.value = true
  root.style.cursor = 'col-resize'
  root.style.userSelect = 'none'

  const move = (next: PointerEvent) => {
    if (next.pointerId !== pointerId) return
    next.preventDefault()
    setWidth(startWidth + startX - next.clientX)
  }
  const end = (next: PointerEvent) => {
    if (next.pointerId === pointerId) finish()
  }
  const finish = () => {
    window.removeEventListener('pointermove', move)
    window.removeEventListener('pointerup', end)
    window.removeEventListener('pointercancel', end)
    window.removeEventListener('blur', finish)
    handle.removeEventListener('lostpointercapture', end)
    root.style.cursor = previousCursor
    root.style.userSelect = previousSelection
    resizing.value = false
    finishResize = undefined
    if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId)
  }
  finishResize = finish
  window.addEventListener('pointermove', move, { passive: false })
  window.addEventListener('pointerup', end)
  window.addEventListener('pointercancel', end)
  window.addEventListener('blur', finish)
  handle.addEventListener('lostpointercapture', end)
  try { handle.setPointerCapture(pointerId) } catch { /* Window listeners also support hosts without pointer capture. */ }
}
function resizeWithKey(event: KeyboardEvent) {
  let width: number
  if (event.key === 'ArrowLeft') width = panelWidth.value + 20
  else if (event.key === 'ArrowRight') width = panelWidth.value - 20
  else if (event.key === 'Home') width = minWidth.value
  else if (event.key === 'End') width = maxWidth.value
  else return
  event.preventDefault()
  setWidth(width)
}
function onViewportResize() {
  finishResize?.()
  viewportWidth.value = window.innerWidth
}

function sourceLabel(table: TableBrief): string {
  return table.run_id ? table.run_title || `运行 ${table.run_id}` : table.conversation_title || '当前会话'
}
async function drop(table: TableBrief) {
  if (!props.detail || table.run_id || table.preview_only || taskRunning.value) return
  const conversationId = props.detail.id
  if (!await confirmDelete({
    title: '删除这张表？', target: table.name,
    description: `这张计算结果表将从「${sourceLabel(table)}」的工作区删除，上传的源文件会保留，AI 后续也会同步感知该表已移除。`,
    confirmText: '删除表格',
    action: () => conversationApi.dropTable(conversationId, table.name, table.conversation_id ?? undefined),
  })) return
  emit('refresh')
}
async function clearTables() {
  if (!props.detail || !tables.value.length || clearingTables.value || taskRunning.value) return
  const conversationId = props.detail.id
  const boundCustomer = props.detail.customer
  const count = tables.value.length
  const hasRunTables = tables.value.some((table) => Boolean(table.run_id))
  const scopeDesc = boundCustomer
    ? `将清理当前对话及客户「${boundCustomer.name}」下你的全部 ${count} 项中间数据`
    : `将清理当前对话的全部 ${count} 项中间数据`
  const extraDesc = hasRunTables
    ? '（含脚本/流程运行快照；清理后相关运行不再支持从中间步骤断点重跑）。上传的原始文件、正式输出文件与已保存流程都会保留，AI 后续也会同步感知这些中间数据已清理。'
    : '。上传的原始文件、正式输出文件与已保存流程都会保留，AI 后续也会同步感知这些中间数据已清理。'
  if (!await confirmDelete({
    title: '清理全部中间数据？',
    target: `共 ${count} 项中间数据`,
    description: scopeDesc + extraDesc,
    confirmText: '确认清理',
    pendingText: '正在清理…',
    action: async () => {
      clearingTables.value = true
      try {
        await conversationApi.clearTables(conversationId)
      } finally {
        clearingTables.value = false
      }
    },
  })) return
  toast.success('已清理中间数据')
  emit('refresh')
}
async function removeFile(file: FileInfo) {
  if (!props.detail) return
  const conversationId = props.detail.id
  const boundCustomer = props.detail.customer
  if (!await confirmDelete({
    title: '删除这个文件？', target: file.filename,
    description: boundCustomer
      ? `删除后，这个文件会从当前对话和客户「${boundCustomer.name}」的文件列表中同步移除。`
      : '删除后，这个文件不再出现在工作区里。',
    confirmText: '删除文件',
    action: () => fileApi.remove(file.file_id, undefined, undefined, conversationId),
  })) return
  emit('refresh')
}
function openFolderFile(file: OutputFolderFile) {
  const full = filesById.value.get(file.file_id)
  if (full) emit('openFile', full)
}
async function removeFolderFile(file: OutputFolderFile) {
  const full = filesById.value.get(file.file_id)
  if (full) await removeFile(full)
}
async function removeFolder(name: string, files: OutputFolderFile[]) {
  if (!props.detail || !files.length) return
  const conversationId = props.detail.id
  const boundCustomer = props.detail.customer
  if (!await confirmDelete({
    title: '删除整个输出文件夹？',
    target: `${name}（共 ${files.length} 个文件）`,
    description: boundCustomer
      ? `删除后，这 ${files.length} 个输出文件会从当前对话和客户「${boundCustomer.name}」的文件列表中同步移除。`
      : `删除后，这 ${files.length} 个输出文件将从工作区移除。`,
    confirmText: `删除全部 ${files.length} 个文件`,
    action: () => fileApi.batchRemove(files.map((file) => file.file_id), { conversationId }),
  })) return
  emit('refresh')
}
// 每个流程的全屏入口：行里的按钮调用对应 RecipeFlow 的 openFullscreen
const flows = new Map<string, { openFullscreen: () => Promise<void> }>()
function setFlow(key: string, el: unknown) {
  if (el) flows.set(key, el as { openFullscreen: () => Promise<void> })
  else flows.delete(key)
}
function stepFlow(recipe: RecipeBrief): RecipeFlowData {
  return recipe.flow ?? {
    inputs: recipe.input_patterns.map((input) => ({ alias: input.alias, kind: input.kind, description: input.description, file_pattern: input.file_pattern })),
    steps: recipe.steps.map((step) => ({ ...step, action: '', formula_kind: step.formula_kind as 'builtin' | 'customer', output: '', inputs: [] })),
    outputs: recipe.outputs.map((name) => ({ name, source: '' })),
  }
}
function progressRecipeFlow(progress: RecipeProgress, recipe?: RecipeBrief): RecipeFlowData {
  return progress.flow || progress.saved?.flow || progress.steps.length || !recipe ? progressFlow(progress) : stepFlow(recipe)
}
/** 流程详情页地址：流程已保存且归属某个客户时才有；临时对话里的流程没有详情页，退回全屏流程图。 */
function recipeDetailRoute(recipeId?: string | null, customerId?: string | null) {
  const customer = customerId || props.detail?.customer?.id
  return recipeId && customer ? { name: 'recipe', params: { id: customer, recipeId } } : null
}
function progressDetailRoute(progress: RecipeProgress, recipe?: RecipeBrief) {
  if (!recipe && !progress.saved) return null
  return recipeDetailRoute(recipe?.recipe_id || progress.saved?.recipe_id || progress.recipeId, recipe?.customer_id)
}
function progressStatus(progress: RecipeProgress): string {
  if (progress.status === 'failed' || progress.failed || ['failed', 'escalated'].includes(progress.runStatus ?? '')) return 'failed'
  if (progress.status !== 'done') return 'running'
  return progress.runStatus === 'warning' ? 'warning' : 'success'
}
function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && !document.querySelector('[role="dialog"]')) emit('close')
}
onMounted(() => {
  window.addEventListener('keydown', onKey)
  window.addEventListener('resize', onViewportResize)
})
onBeforeUnmount(() => {
  finishResize?.()
  window.removeEventListener('keydown', onKey)
  window.removeEventListener('resize', onViewportResize)
})
</script>

<template>
  <button type="button" class="execution-backdrop" aria-label="收起工作区面板" @click="emit('close')" />
  <aside id="workspace-panel" class="execution-panel app-panel" :class="{ 'is-resizing': resizing }" :style="{ width: `${panelWidth}px` }" aria-label="工作区面板">
    <div
      class="execution-resizer"
      role="separator"
      :tabindex="maxWidth > minWidth ? 0 : -1"
      aria-label="调整工作区面板宽度"
      aria-orientation="vertical"
      aria-controls="workspace-panel"
      :aria-valuemin="minWidth"
      :aria-valuemax="maxWidth"
      :aria-valuenow="panelWidth"
      :aria-valuetext="`${panelWidth} 像素`"
      title="拖动调整宽度"
      @pointerdown="startResize"
      @keydown="resizeWithKey"
    />
    <div class="flex min-h-0 flex-1 flex-col overflow-hidden rounded-[13px]">
    <div class="flex h-10 shrink-0 items-center px-4">
      <span class="text-[15px] font-semibold tracking-tight text-ink">工作区面板</span>
    </div>
    <div class="shrink-0 px-4 pb-2">
      <div class="grid grid-cols-5 gap-0.5 rounded-xl bg-paper p-1 text-xs" role="tablist" aria-label="工作区面板分类">
        <button
          v-for="item in tabs"
          :id="`execution-tab-${item.key}`"
          :key="item.key"
          type="button"
          role="tab"
          :aria-selected="tab === item.key"
          aria-controls="execution-content"
          class="rounded-lg py-1.5 text-center transition"
          :class="tab === item.key ? 'bg-white font-medium text-ink shadow-xs' : 'text-mute hover:text-ink'"
          @click="tab = item.key"
        >
          {{ item.label }}
        </button>
      </div>
    </div>

    <div id="execution-content" role="tabpanel" :aria-labelledby="`execution-tab-${tab}`" class="min-h-0 flex-1 overflow-y-auto px-4 pb-4 pt-2" :class="{ 'flex flex-col': emptyState || tab === 'privacy' }">
      <div v-if="emptyState" class="flex flex-1 flex-col items-center justify-center gap-3 py-8 text-center text-sm text-faint">
        <WorkspaceEmptyIcon :kind="emptyState.kind" />
        <p>{{ emptyState.text }}</p>
      </div>
      <ExecutionUsage v-else-if="tab === 'usage'" :message="message" :messages="messages" :refreshing="refreshingUsage" @refresh="emit('refresh')" />
      <ExecutionPrivacy v-else-if="tab === 'privacy'" :detail="detail" :message="message" />
      <template v-else-if="tab === 'recipes'">
        <!-- 每个流程一张卡片：标题 + 打开流程详情页（未保存到客户的流程没有详情页，退回全屏流程图），下面是与对话里一致的流程图 -->
        <article v-for="{ progress, recipe, version } in recipeSections.progresses" :key="progress.key" class="workspace-recipe-card mb-2 min-w-0 rounded-xl border border-line/80 bg-white transition hover:border-ink/20">
          <div class="flex min-w-0 items-center gap-2 px-3.5 pb-1 pt-2.5">
            <h3 class="min-w-0 flex-1 truncate text-sm font-medium text-ink" :title="recipe?.name || progress.saved?.name || progress.recipeName || '处理流程'">{{ recipe?.name || progress.saved?.name || progress.recipeName || '处理流程' }}</h3>
            <RouterLink v-if="progressDetailRoute(progress, recipe)" :to="progressDetailRoute(progress, recipe)!" target="_blank" rel="noopener noreferrer" class="icon-btn size-7 shrink-0" title="打开流程详情" aria-label="在新标签页打开流程详情"><SquareArrowOutUpRight class="size-3.5" /></RouterLink>
            <button v-else type="button" class="icon-btn size-7 shrink-0" title="全屏" aria-label="全屏查看流程图" aria-haspopup="dialog" :disabled="!(progress.flow || progress.saved?.flow || progress.steps.length || recipe)" @click="flows.get(progress.key)?.openFullscreen()"><Maximize2 class="size-3.5" /></button>
          </div>
          <div v-if="progress.flow || progress.saved?.flow || progress.steps.length || recipe" class="px-3.5 pb-3 pt-1.5">
            <RecipeFlow
              :ref="(el) => setFlow(progress.key, el)"
              toolbar-placement="hidden"
              :flow="progressRecipeFlow(progress, recipe)"
              :states="progress.steps"
              :context="{
                title: recipe?.name || progress.saved?.name || progress.recipeName,
                recipeId: progress.saved?.recipe_id || progress.recipeId || progress.recipe?.id,
                version, recipe: recipe?.recipe || progress.recipe, runId: progress.runId,
                customerId: recipe?.customer_id || detail?.customer?.id, conversationId: detail?.id,
                files: detail?.files, resultFiles: progress.files || (progress.file ? [progress.file] : []),
                running: !['done', 'failed'].includes(progress.status), failed: progressStatus(progress) === 'failed', deleted: progress.deleted,
              }"
              @changed="emit('refresh')"
            />
          </div>
        </article>
        <article v-for="recipe in recipeSections.saved" :key="recipe.recipe_id" class="workspace-recipe-card mb-2 min-w-0 rounded-xl border border-line/80 bg-white transition hover:border-ink/20">
          <div class="flex min-w-0 items-center gap-2 px-3.5 pb-1 pt-2.5">
            <h3 class="min-w-0 flex-1 truncate text-sm font-medium text-ink" :title="recipe.name">{{ recipe.name }}</h3>
            <RouterLink v-if="recipeDetailRoute(recipe.recipe_id, recipe.customer_id)" :to="recipeDetailRoute(recipe.recipe_id, recipe.customer_id)!" target="_blank" rel="noopener noreferrer" class="icon-btn size-7 shrink-0" title="打开流程详情" aria-label="在新标签页打开流程详情"><SquareArrowOutUpRight class="size-3.5" /></RouterLink>
            <button v-else type="button" class="icon-btn size-7 shrink-0" title="全屏" aria-label="全屏查看流程图" aria-haspopup="dialog" @click="flows.get(`saved:${recipe.recipe_id}`)?.openFullscreen()"><Maximize2 class="size-3.5" /></button>
          </div>
          <div class="px-3.5 pb-3 pt-1.5">
            <RecipeFlow
              :ref="(el) => setFlow(`saved:${recipe.recipe_id}`, el)" toolbar-placement="hidden"
              :flow="stepFlow(recipe)"
              :context="{ title: recipe.name, recipeId: recipe.recipe_id, version: recipe.version, customerId: recipe.customer_id, conversationId: recipe.conversation_id || detail?.id, recipe: recipe.recipe, files: detail?.files }"
              @changed="emit('refresh')"
            />
          </div>
        </article>
      </template>

      <template v-else-if="tab === 'files'">
        <div v-for="group in fileGroups" :key="group.key" class="mb-5">
          <div class="label-mini mb-2 flex items-center gap-2">
            <span>{{ group.label }}</span>
            <span class="font-normal tabular-nums tracking-normal">{{ group.files.length }}</span>
            <button
              v-if="group.key === 'output' && group.files.length >= 2"
              type="button"
              class="btn-text ml-auto h-6 gap-1 px-1.5 text-[11px] font-medium text-ink"
              :disabled="downloadingGroup === group.key"
              @click="downloadGroupZip(group.key, group.files)"
            >
              <LoaderCircle v-if="downloadingGroup === group.key" class="size-3 animate-spin" /><Download v-else class="size-3" />
              {{ downloadingGroup === group.key ? '打包中…' : '打包下载' }}
            </button>
          </div>
          <template v-for="entry in (fileEntriesByGroup.get(group.key) ?? [])" :key="entry.key">
            <OutputFolderCard
              v-if="entry.kind === 'folder'"
              class="mb-1.5"
              :name="entry.name"
              :files="entry.files"
              :created-at="entry.createdAt"
              variant="compact"
              removable
              show-privacy
              :conversation-id="detail?.id"
              @preview="openFolderFile"
              @remove-file="removeFolderFile"
              @remove-folder="(files) => removeFolder(entry.name, files)"
            />
            <div v-else class="mb-1.5 flex items-center gap-2.5 rounded-xl border border-line/80 bg-white px-3 py-2 transition hover:border-ink/20">
              <FileArchive v-if="isArchiveFile(entry.file)" class="size-4 shrink-0 text-[#4a4743]" />
              <FileCheck2 v-else-if="entry.file.kind === 'expected'" class="size-4 shrink-0 text-[#4a4743]" />
              <Sheet v-else class="size-4 shrink-0" :class="entry.file.kind === 'output' ? 'text-ink' : 'text-[#4a4743]'" />
              <a v-if="isArchiveFile(entry.file)" :href="entry.file.download_url" class="min-w-0 flex-1 truncate rounded text-left text-[13px] font-medium underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40" :title="entry.file.filename">{{ entry.file.filename }}</a>
              <button v-else type="button" class="min-w-0 flex-1 truncate rounded text-left text-[13px] font-medium underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40" :title="entry.file.filename" :aria-label="`查看 ${entry.file.filename}`" @click="emit('openFile', entry.file)">{{ entry.file.filename }}</button>
              <div class="-mr-1.5 flex shrink-0 items-center">
                <PrivacyStatusIcon :status="privacy[entry.file.file_id]" :file="entry.file" :conversation-id="detail?.id" class="size-7" />
                <a :href="entry.file.download_url" class="icon-btn size-7" :aria-label="`下载 ${entry.file.filename}`" title="下载"><Download class="size-4" /></a>
                <button type="button" class="icon-btn size-7 hover:text-error" :aria-label="`删除 ${entry.file.filename}`" title="删除" @click="removeFile(entry.file)"><Trash2 class="size-4" /></button>
              </div>
            </div>
          </template>
        </div>
      </template>

      <template v-else-if="tab === 'data'">
        <div>
          <div class="label-mini mb-2 flex items-center gap-2">
            <span>中间数据</span>
            <span class="font-normal tabular-nums tracking-normal">{{ tables.length }}</span>
            <button
              v-if="tables.length"
              type="button"
              class="btn-text ml-auto h-6 gap-1 px-1.5 text-[11px] font-medium text-mute hover:!text-error disabled:cursor-not-allowed disabled:opacity-45"
              :disabled="clearingTables || taskRunning"
              :title="taskRunning ? '任务运行中，完成后可清理中间数据' : '清理全部中间数据'"
              aria-label="清理全部中间数据"
              @click="clearTables"
            >
              <LoaderCircle v-if="clearingTables" class="size-3 animate-spin" /><Trash2 v-else class="size-3" />
              {{ clearingTables ? '清理中…' : '清理' }}
            </button>
          </div>
          <div v-for="table in tables" :key="executionTableKey(table)" class="group mb-1.5 rounded-xl border border-line/80 bg-white px-3 py-2.5 transition hover:border-ink/20">
            <div class="flex items-center gap-2">
              <FileCheck2 v-if="table.role === 'expected'" class="size-4 shrink-0 text-[#4a4743]" />
              <Sheet v-else class="size-4 shrink-0 text-[#4a4743]" />
              <span class="min-w-0 flex-1 truncate font-mono text-[13px] font-medium" :title="table.name">{{ table.name }}</span>
              <span class="shrink-0 font-mono text-[11px] text-faint">{{ table.preview_only ? '预览 · ' : '' }}{{ table.rows }}×{{ table.cols }}</span>
            </div>
            <div class="mt-1 truncate text-[11px] text-faint" :title="sourceLabel(table)">{{ [table.label, detail?.customer ? sourceLabel(table) : ''].filter(Boolean).join(' · ') }}</div>
            <div class="mt-2 flex gap-1 opacity-70 transition group-hover:opacity-100">
              <button class="btn-text px-1.5 text-xs" @click="emit('openTable', table)"><Eye class="size-3.5" />查看</button>
              <button v-if="!table.run_id && !table.preview_only" class="btn-text px-1.5 text-xs hover:!text-error disabled:cursor-not-allowed disabled:opacity-45" :disabled="taskRunning" :title="taskRunning ? '任务运行中，完成后可删除' : undefined" :aria-label="`删除中间表 ${table.name}`" @click="drop(table)"><Trash2 class="size-3.5" />删除</button>
            </div>
          </div>
        </div>
      </template>

    </div>
    </div>
  </aside>
</template>

<style scoped>
.execution-panel {
  position: relative;
  display: flex;
  height: 100%;
  flex: none;
  flex-direction: column;
  border-radius: 14px;
  background: var(--color-panel);
}
.execution-resizer {
  position: absolute;
  inset: 14px auto 14px -10px;
  z-index: 2;
  width: 10px;
  cursor: col-resize;
  touch-action: none;
  outline: none;
}
.execution-resizer::after {
  position: absolute;
  inset: 0 auto 0 4px;
  width: 2px;
  border-radius: 9999px;
  background: transparent;
  content: '';
  transition: background-color 150ms;
}
.execution-resizer:hover::after,
.execution-resizer:focus-visible::after {
  background: rgb(11 11 12 / 0.2);
}
.is-resizing .execution-resizer::after {
  background: rgb(11 11 12 / 0.36);
}
.execution-backdrop { display: none; }
@media (max-width: 1279px) {
  .execution-panel {
    position: fixed;
    top: 8px;
    right: 8px;
    bottom: 8px;
    z-index: 35;
    height: auto;
    max-width: calc(100vw - 16px);
    box-shadow: -8px 0 36px rgb(0 0 0 / 0.12);
  }
  .execution-resizer {
    inset: 14px auto 14px 0;
  }
  .execution-backdrop {
    position: fixed;
    inset: 0;
    z-index: 34;
    display: block;
    background: #00000020;
  }
}
</style>
