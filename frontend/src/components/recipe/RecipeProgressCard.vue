<script setup lang="ts">
/**
 * 对话里的处理卡片：实时展示规划、执行（含自动修复）、校验和比对，按请求展示流程保存结果。
 * 执行已有流程（重复执行）也用这张卡片。
 */
import { ChevronRight, CircleAlert, Download, ExternalLink, Eye, Sheet, LoaderCircle, ShieldCheck } from '@lucide/vue'
import { computed, ref } from 'vue'

import { fileApi } from '@/api'
import { errorText } from '@/api/http'
import type { FileInfo } from '@/api/types'
import RecipeIcon from '@/components/brand/RecipeIcon.vue'
import Mascot from '@/components/brand/Mascot.vue'
import OutputFolderCard from '@/components/common/OutputFolderCard.vue'
import StatusPill from '@/components/common/StatusPill.vue'
import type { RecipeProgress } from '@/composables/chatModel'
import { inferOutputFolderName, OUTPUT_FOLDER_THRESHOLD, progressDeliveryFiles } from '@/composables/deliveryFiles'
import { recipeFailure } from '@/composables/messagePresentation'
import { progressFlow } from '@/composables/recipeFlow'
import { isWorkflowArtifact } from '@/composables/recipeDeliveries'
import { userFacingText } from '@/composables/timelinePresentation'
import { useToast } from '@/composables/useToast'

import DiffCards from './DiffCards.vue'
import RecipeFlow from './RecipeFlow.vue'
import VerifyBadge from './VerifyBadge.vue'

const props = defineProps<{ progress: RecipeProgress; customerId?: string | null; conversationId?: string | null; files?: FileInfo[] }>()
const emit = defineEmits<{ previewFile: [file: FileInfo]; refresh: [] }>()
const toast = useToast()
const openingFile = ref<string | null>(null)
const downloadingZip = ref(false)
const resultFiles = computed(() => progressDeliveryFiles(props.progress))
const resultFolderName = computed(() =>
  inferOutputFolderName(resultFiles.value, props.progress.saved?.name || props.progress.recipeName || '流程输出结果'),
)

async function downloadAllResultZip() {
  if (downloadingZip.value || resultFiles.value.length < 2) return
  downloadingZip.value = true
  try {
    const base = (props.progress.saved?.name || props.progress.recipeName || '流程结果').replace(/[\\/:*?"<>|]+/g, '_')
    await fileApi.downloadZip(resultFiles.value.map((file) => file.file_id), `${base}_${resultFiles.value.length}个文件.zip`)
  } catch (error) {
    toast.error(errorText(error))
  } finally {
    downloadingZip.value = false
  }
}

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

const showEvidence = ref(false)
const showDetail = ref(false) // 流程直接展示，校验和比对详情按需展开

const MODE_LABEL = { learn: '规划处理步骤', revise: '调整处理步骤', replay: '执行已有流程' }
const STATUS_LABEL: Record<string, string> = {
  thinking: '规划中', running: '执行中', verifying: '比对中', refining: '修正中', done: '完成', failed: '没有完成',
}

const flow = computed(() => {
  if (!isWorkflowArtifact(props.progress)) return null
  if (!props.progress.flow && !props.progress.saved?.flow && !props.progress.steps.length) return null
  return progressFlow(props.progress)
})

const busy = computed(() => ['thinking', 'running', 'verifying', 'refining'].includes(props.progress.status))
const failure = computed(() => {
  const value = recipeFailure(props.progress)
  return value && { ...value, summary: userFacingText(value.summary, '本次处理未完成，需要调整处理方式后重试。', 400) }
})
const renames = computed(() => props.progress.inputs.filter((i) => Object.keys(i.renames).length || i.warnings.length))
const hasDetails = computed(() => !!(props.progress.verify || props.progress.validation || props.progress.evidence?.length || renames.value.length || failure.value?.detail))
const pillStatus = computed(() => {
  if (busy.value) return 'running'
  if (props.progress.status === 'failed') return 'failed'
  return props.progress.runStatus === 'warning' ? 'warning' : 'success'
})
const doneCount = computed(() => props.progress.steps.filter((s) => ['success', 'warning', 'repaired'].includes(s.status)).length)
const currentStep = computed(() => props.progress.steps.find((s) => s.status === 'running' || s.status === 'repairing'))
const busyText = computed(() => {
  const p = props.progress
  if (p.status === 'verifying') return '正在和你给的结果样例比对…'
  if (p.status === 'refining') return `发现有出入，正在修正（第 ${p.round} 轮）…`
  if (currentStep.value) return `第 ${doneCount.value + 1}/${p.steps.length} 步 · ${currentStep.value.name}`
  return '正在理解需求与整理处理步骤…'
})
</script>

<template>
  <div class="card-soft relative min-w-0 animate-rise overflow-hidden">
    <!-- 标题 -->
    <div class="flex items-center gap-3 border-b border-line bg-paper/60 py-3 pl-4" :class="flow ? 'pr-[238px] max-sm:pr-4 max-sm:pb-12' : 'pr-4'">
      <RecipeIcon kind="workflow" :size="30" class="shrink-0" />
      <div class="flex min-w-0 flex-1 items-center gap-2">
        <span class="truncate text-[14px] font-semibold leading-6">{{ progress.saved?.name || progress.recipeName || MODE_LABEL[progress.mode] }}</span>
        <span v-if="progress.deleted" class="tag shrink-0 whitespace-nowrap">流程已删除</span>
        <span v-else-if="progress.saved" class="tag shrink-0 !bg-[#6265DC]/10 !text-[#6265DC]">v{{ progress.saved.version }}</span>
        <span v-else-if="progress.mode === 'replay' && progress.recipeVersion" class="tag shrink-0 !bg-[#6265DC]/10 !text-[#6265DC]">v{{ progress.recipeVersion }}</span>
      </div>
    </div>

    <div v-if="flow || busy || progress.runSummary || progress.questions?.length || failure || hasDetails" class="space-y-3 px-4 py-3.5">
      <!-- 进行中：一条细进度，不展开细节 -->
      <div v-if="busy" class="space-y-2">
        <div class="flex items-center gap-3">
          <Mascot v-if="!progress.steps.length" :size="36" mood="thinking" :shadow="false" />
          <div class="min-w-0 flex-1 truncate text-sm text-mute">{{ busyText }}</div>
        </div>
        <div v-if="progress.steps.length" class="h-1.5 overflow-hidden rounded-full bg-paper">
          <div class="h-full rounded-full bg-ink transition-all duration-500" :style="{ width: `${Math.round((doneCount / progress.steps.length) * 100)}%` }" />
        </div>
      </div>

      <!-- 结束：一句话小结 -->
      <p v-else-if="progress.runSummary && !failure" class="text-[13px] leading-relaxed text-mute">{{ userFacingText(progress.runSummary, '处理已结束，请查看结果。', 600) }}</p>

      <!-- 需要确认的问题 -->
      <div v-if="progress.questions?.length" class="rounded-xl border border-line/80 bg-paper/55 px-3.5 py-2.5 text-[13px]">
        <div class="mb-1 text-xs font-medium text-mute">待确认</div>
        <ul class="list-disc space-y-0.5 pl-4 text-ink/90">
          <li v-for="q in progress.questions" :key="q.question">{{ q.question }}<span v-if="q.options?.length" class="text-faint">（{{ q.options.join(' / ') }}）</span></li>
        </ul>
      </div>

      <!-- 失败 -->
      <div v-if="failure" class="flex gap-2.5 text-[13px] leading-relaxed">
        <CircleAlert class="mt-0.5 size-4 shrink-0 text-error" />
        <div class="min-w-0 space-y-1">
          <p class="text-ink">{{ failure.summary }}</p>
          <p class="text-mute">{{ failure.nextStep }}</p>
        </div>
      </div>

      <!-- 明确保存或重复执行已有流程时展示流程图。 -->
      <RecipeFlow v-if="flow" :flow="flow" :states="progress.steps" toolbar-placement="card" :context="{
        title: progress.saved?.name || progress.recipeName,
        recipeId: progress.saved?.recipe_id || progress.recipeId || progress.recipe?.id,
        version: progress.saved?.version ?? progress.recipeVersion ?? progress.recipe?.version,
        customerId, conversationId, files, recipe: progress.recipe, runId: progress.runId,
        resultFiles, running: busy, failed: !!failure, deleted: progress.deleted,
      }" @changed="emit('refresh')" />

      <!-- 超过 3 个输出文件时以文件夹形式汇聚展示，支持打开浏览与一键脱敏还原打包下载 -->
      <OutputFolderCard
        v-if="resultFiles.length > OUTPUT_FOLDER_THRESHOLD"
        :name="resultFolderName"
        :files="resultFiles"
        variant="card"
        :opening-file-id="openingFile"
        @preview="(file) => previewFile(file.file_id)"
      />

      <!-- 校验、比对与错误详情：默认收起 -->
      <div v-if="hasDetails">
        <button class="flex items-center gap-1 text-xs text-mute hover:text-ink" :aria-expanded="showDetail" @click="showDetail = !showDetail">
          <ChevronRight class="size-3.5 transition" :class="{ 'rotate-90': showDetail }" />{{ showDetail ? '收起处理详情' : failure ? '查看错误详情和校验' : '查看校验和处理详情' }}
        </button>
        <div v-if="showDetail" class="mt-3 space-y-3">
          <div v-if="failure?.detail" class="rounded-xl bg-paper px-3 py-2.5 text-xs leading-5">
            <h4 class="mb-1 font-medium">错误详情</h4>
            <p class="whitespace-pre-wrap break-words text-mute [overflow-wrap:anywhere]">{{ failure.detail }}</p>
          </div>
          <!-- 证据：输入 vs 人工结果 -->
          <div v-if="progress.evidence?.length">
            <button class="btn-text -ml-2 text-xs" @click="showEvidence = !showEvidence">
              🔍 比对了输入和人工结果，发现 {{ progress.evidence.reduce((n, c) => n + c.highlights.length, 0) }} 处关键变化
              <span class="text-faint">{{ showEvidence ? '收起' : '展开' }}</span>
            </button>
            <DiffCards v-if="showEvidence" class="mt-2" :cards="progress.evidence" />
          </div>

          <!-- 输入识别 -->
          <div v-if="renames.length" class="space-y-1">
            <div v-for="inp in renames" :key="inp.alias" class="flex flex-wrap items-center gap-1.5 text-xs text-mute">
              <Sheet class="size-3.5" />
              <span class="font-medium text-ink">{{ inp.alias }}</span> ← {{ inp.filename }}
              <span v-for="(std, raw) in inp.renames" :key="raw" class="rounded bg-info/10 px-1.5 text-info">{{ raw }} → {{ std }}</span>
              <span v-for="w in inp.warnings" :key="w" class="rounded bg-warning/10 px-1.5 text-[#8a5a00]">{{ w }}</span>
            </div>
          </div>

          <!-- 比对 / 校验 -->
          <VerifyBadge v-if="progress.verify" :report="progress.verify" :rounds="progress.verifyHistory.length" />
          <div v-if="progress.validation" class="flex items-center gap-2 text-xs text-mute">
            <ShieldCheck class="size-4" :class="progress.validation.status === 'fail' ? 'text-error' : progress.validation.status === 'warn' ? 'text-warning' : 'text-success'" />
            运行校验：{{ progress.validation.summary }}
          </div>
        </div>
      </div>
    </div>

    <!-- 操作 -->
    <div class="flex flex-wrap items-center gap-2 border-t border-line px-4 py-3">
      <StatusPill :status="pillStatus" :label="STATUS_LABEL[progress.status]" class="shrink-0 whitespace-nowrap" />
      <div v-if="resultFiles.length || (progress.saved && customerId)" class="ml-auto flex max-w-full flex-wrap items-center justify-end gap-2">
        <template v-if="resultFiles.length <= OUTPUT_FOLDER_THRESHOLD">
          <div v-for="file in resultFiles" :key="file.file_id" class="flex max-w-full flex-wrap items-center gap-2">
            <span v-if="resultFiles.length > 1" class="min-w-0 break-words text-xs text-mute">{{ file.filename }}</span>
            <button type="button" class="btn-line h-7 gap-1 rounded-lg px-2.5 py-0 text-xs" :disabled="!!openingFile" :aria-label="`查看 ${file.filename}`" @click="previewFile(file.file_id)"><LoaderCircle v-if="openingFile === file.file_id" class="size-3.5 animate-spin" /><Eye v-else class="size-3.5" />查看</button>
            <a :href="file.download_url" class="btn-ink h-7 gap-1 rounded-lg px-2.5 py-0 text-xs" :aria-label="`下载 ${file.filename}`"><Download class="size-3.5" />下载</a>
          </div>
          <button v-if="resultFiles.length >= 2" type="button" class="btn-line h-7 gap-1 rounded-lg px-2.5 py-0 text-xs" :disabled="downloadingZip" @click="downloadAllResultZip">
            <LoaderCircle v-if="downloadingZip" class="size-3.5 animate-spin" /><Download v-else class="size-3.5" />打包下载 (.zip)
          </button>
        </template>
        <RouterLink v-if="progress.saved && customerId" :to="{ name: 'customer', params: { id: customerId }, query: { tab: 'recipes' } }" class="btn-text">
          在客户页查看<ExternalLink class="size-3.5" />
        </RouterLink>
      </div>
    </div>

  </div>
</template>
