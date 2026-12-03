<script setup lang="ts">
/** Shared flow canvas; selection and inspection are managed by the containing view. */
import { Check, CircleAlert, Folder, Sheet, LoaderCircle, TriangleAlert, Wrench } from '@lucide/vue'
import { computed } from 'vue'

import type { FlowStep, RecipeFlowData } from '@/api/types'
import RecipeIcon, { type RecipeIconKind } from '@/components/brand/RecipeIcon.vue'
import { formulaArt, percent, type StepState } from '@/composables/chatModel'
import { inferOutputFolderName, OUTPUT_FOLDER_THRESHOLD } from '@/composables/deliveryFiles'
import { flowInputFiles, flowOutputFiles } from '@/composables/recipeFlow'
import type { FlowFileNode } from '@/composables/recipeFlowInteraction'
import { outputRuleSummary, recipeStepTitle, recipeToolKind, recipeToolLabel } from '@/composables/recipeTools'

const props = withDefaults(
  defineProps<{
    flow: RecipeFlowData
    states?: StepState[]
    direction?: 'horizontal' | 'vertical'
    activeStep?: number | null
    selectedFileKey?: string | null
    compact?: boolean
    busy?: boolean
    failed?: boolean
  }>(),
  { states: () => [], direction: 'horizontal', activeStep: null, selectedFileKey: null, compact: false, busy: false, failed: false },
)
const emit = defineEmits<{ select: [stepId: number]; selectFile: [file: FlowFileNode] }>()

type Tone = 'idle' | 'pending' | 'active' | 'completed' | 'warning' | 'failed'
const stateById = computed(() => new Map(props.states.map((step) => [step.step_id, step])))
const STATUS_LABELS: Record<StepState['status'], string> = {
  pending: '等待执行', running: '执行中', repairing: '修复中', success: '已完成',
  repaired: '已修复', warning: '有提示', failed: '执行失败',
}
const finished = (status?: StepState['status']) => !!status && ['success', 'repaired', 'warning'].includes(status)

function state(id: number) {
  return stateById.value.get(id)
}
function stateLabel(id: number) {
  const status = state(id)?.status
  return status ? STATUS_LABELS[status] : ''
}
function stepTone(id: number): Tone {
  const status = state(id)?.status
  if (!status) return props.states.length ? 'pending' : 'idle'
  if (status === 'running' || status === 'repairing') return 'active'
  if (status === 'success' || status === 'repaired') return 'completed'
  return status
}
function stateIcon(id: number) {
  switch (state(id)?.status) {
    case 'running': return LoaderCircle
    case 'repairing':
    case 'repaired': return Wrench
    case 'success': return Check
    case 'warning': return TriangleAlert
    case 'failed': return CircleAlert
    default: return null
  }
}
function art(step: FlowStep): RecipeIconKind {
  const kind = recipeToolKind(step)
  if (kind === 'logic') return 'spark'
  if (kind === 'sql') return 'sql'
  if (kind === 'python') return 'code'
  return formulaArt(step.formula, step.formula_kind) as RecipeIconKind
}
function stepLabel(step: FlowStep) {
  return `查看第 ${step.id} 步：${step.name}${stateLabel(step.id) ? `，${stateLabel(step.id)}` : ''}`
}
function rowsText(step?: StepState) {
  const report = step?.report
  if (!report) return ''
  const kind = recipeToolKind(report)
  if ((kind === 'python' || kind === 'logic') && !report.columns?.length) return report.output_files?.length ? `${report.output_files.length} 个文件` : '处理完成'
  if (report.rows_out === undefined) return ''
  const first = report.rows_in ? Object.values(report.rows_in)[0] : undefined
  return first !== undefined ? `${first} → ${report.rows_out} 行` : `${report.rows_out} 行`
}

const inputs = computed<FlowFileNode[]>(() => {
  const files = flowInputFiles(props.flow)
  return files.length ? files.map((file, index) => ({
    key: `input:${index}:${file.name}`, direction: 'input', name: file.name,
    aliases: [...file.aliases], pattern: file.file_pattern,
    fileId: (file as typeof file & { file_id?: string }).file_id,
  })) : [{ key: 'input:unrecorded', direction: 'input', name: '输入文件未记录', aliases: [] }]
})
const outputs = computed<FlowFileNode[]>(() => {
  const files = flowOutputFiles(props.flow)
  if (!files.length) return [{ key: 'output:unrecorded', direction: 'output', name: '输出文件未记录', aliases: [] }]
  // 流程定义或运行结果超过 3 个输出文件时，在画布中汇聚为单个文件夹节点，点击即可打开文件夹查看或打包下载。
  if (files.length > OUTPUT_FOLDER_THRESHOLD) {
    const fileIds = files.map((file) => file.file_id).filter((id): id is string => Boolean(id))
    const sources = [...new Set(files.flatMap((file) => [file.source, ...(file.sources ?? [])]).filter(Boolean))]
    const folderName = inferOutputFolderName(files.map((file) => ({ filename: file.name })), `共 ${files.length} 个输出文件`)
    return [{
      key: `output:folder:${files.length}`,
      direction: 'output',
      name: folderName,
      aliases: [],
      source: sources[0],
      sources,
      mode: 'dynamic',
      sampleNames: files.slice(0, 5).map((file) => file.name),
      sampleCount: files.length,
      batchCount: files.length,
      batchFileIds: fileIds.length ? fileIds : undefined,
    }]
  }
  return files.map((file, index) => ({
    key: `output:${index}:${file.rule_id || file.name}`, direction: 'output', name: file.name,
    aliases: [], source: file.source, sources: [...(file.sources ?? [])],
    fileId: file.file_id,
    mode: file.mode,
    ruleId: file.rule_id,
    pattern: file.pattern,
    extensions: file.extensions ? [...file.extensions] : undefined,
    minCount: file.min_count,
    maxCount: file.max_count,
    description: file.description,
    sampleNames: file.sample_names ? [...file.sample_names] : undefined,
    sampleCount: file.sample_count,
    stepId: file.step_id,
    batchCount: file.batch_count,
    batchFileIds: file.batch_file_ids ? [...file.batch_file_ids] : undefined,
  }))
})
function isOutputFolderNode(file: FlowFileNode): boolean {
  return file.direction === 'output' && ((file.batchCount ?? 0) > 1 || (file.sampleCount ?? 0) > OUTPUT_FOLDER_THRESHOLD || file.mode === 'dynamic')
}
function outputSubtitle(file: FlowFileNode): string {
  if (file.batchCount && file.batchCount > 1) return `共 ${file.batchCount} 个文件 · 点击打开或打包下载`
  if (file.mode === 'dynamic') {
    return outputRuleSummary({
      mode: 'dynamic', pattern: file.pattern, extensions: file.extensions,
      min_count: file.minCount, max_count: file.maxCount,
      sample_names: file.sampleNames, sample_count: file.sampleCount,
    })
  }
  return ''
}
function fileLabel(file: FlowFileNode) {
  return `查看${file.direction === 'input' ? '输入' : '输出'}文件：${file.name}${file.aliases.length ? `，包含 ${file.aliases.join('、')}` : ''}`
}

// The output edge represents delivery: it runs during the final step and export,
// and cannot become complete while any step is pending, running, or failed.
const outputTone = computed<Tone>(() => {
  if (props.failed) return 'failed'
  if (!props.states.length || !props.flow.steps.length) return 'idle'
  const states = props.flow.steps.map((step) => state(step.id))
  if (states.some((step) => step?.status === 'failed')) return 'failed'
  if (states.every((step) => finished(step?.status))) {
    if (props.busy) return 'active'
    return states.some((step) => step?.status === 'warning') ? 'warning' : 'completed'
  }
  const final = states[states.length - 1]
  if (states.slice(0, -1).every((step) => finished(step?.status)) && (final?.status === 'running' || final?.status === 'repairing')) return 'active'
  return 'pending'
})
const inputTone = computed<Tone>(() => props.flow.steps[0] ? stepTone(props.flow.steps[0].id) : 'idle')
</script>

<template>
  <div
    v-if="direction === 'horizontal'"
    class="recipe-flow-canvas overflow-x-auto pb-2"
    :class="{ 'recipe-flow-compact': compact }"
    role="group"
    aria-label="处理流程图"
    tabindex="0"
  >
    <div class="recipe-flow-row flex min-w-max items-center gap-0">
      <div class="flex flex-col justify-center gap-2 pr-1">
        <button
          v-for="file in inputs"
          :key="file.key"
          type="button"
          class="recipe-flow-file recipe-flow-input flex items-center gap-2 rounded-xl border border-line bg-white py-1.5 pl-1.5 pr-3 text-left"
          :class="{ 'is-selected': selectedFileKey === file.key }"
          :aria-label="fileLabel(file)"
          :aria-pressed="selectedFileKey === file.key"
          :title="file.aliases.join('、') || file.name"
          @click="emit('selectFile', file)"
        >
          <span class="recipe-flow-file-icon flex shrink-0 items-center justify-center rounded-lg bg-paper" :class="compact ? 'size-7' : 'size-[26px]'"><Sheet class="size-4 text-[#4a4743]" /></span>
          <span class="min-w-0 leading-tight">
            <span class="recipe-flow-file-name block text-[13px] font-medium">{{ file.name }}</span>
            <span v-if="!compact && outputSubtitle(file)" class="mt-0.5 block text-[11px] text-white/70">{{ outputSubtitle(file) }}</span>
          </span>
        </button>
      </div>

      <template v-for="step in flow.steps" :key="step.id">
        <div class="recipe-flow-connector flex w-9 shrink-0 items-center" :class="`is-${stepTone(step.id)}`" aria-hidden="true">
          <svg width="36" height="12" viewBox="0 0 36 12">
            <line class="flow-line" x1="2" y1="6" x2="30" y2="6" />
            <path d="M28 2l5 4-5 4" />
          </svg>
        </div>
        <button
          type="button"
          class="recipe-flow-step group relative flex w-[212px] shrink-0 flex-col rounded-2xl border border-line bg-white p-3 text-left"
          :class="[`is-${stepTone(step.id)}`, { 'is-selected': activeStep === step.id }]"
          :data-flow-step="step.id"
          :aria-label="stepLabel(step)"
          :aria-pressed="activeStep === step.id"
          :title="compact ? step.description : undefined"
          @click="emit('select', step.id)"
        >
          <span v-if="compact && state(step.id)" class="recipe-flow-status absolute right-1.5 top-1.5 flex size-4 items-center justify-center rounded-full bg-white/90" :class="`is-${stepTone(step.id)}`" aria-hidden="true">
            <component :is="stateIcon(step.id)" v-if="stateIcon(step.id)" class="size-3" :class="{ 'flow-spinner': state(step.id)?.status === 'running' }" />
            <span v-else class="size-1.5 rounded-full bg-faint" />
          </span>
          <span class="recipe-flow-step-art flex w-full items-center gap-2">
            <span v-if="!compact" class="flex size-5 shrink-0 items-center justify-center rounded-full bg-ink text-[11px] font-semibold text-white">{{ step.id }}</span>
            <RecipeIcon :kind="art(step)" :size="compact ? 32 : 24" />
            <span v-if="!compact" class="tag ml-auto">{{ recipeToolLabel(step) }}</span>
          </span>
          <span class="recipe-flow-step-name mt-2 block text-[13.5px] font-semibold leading-snug" :title="step.name">{{ recipeStepTitle(step) }}</span>
          <span v-if="!compact" class="mt-1 line-clamp-2 text-xs leading-relaxed text-mute">{{ step.description }}</span>
          <span v-if="!compact && state(step.id)" class="mt-auto flex w-full items-center gap-1.5 pt-2.5 text-[11px] text-faint">
            <component :is="stateIcon(step.id)" v-if="stateIcon(step.id)" class="recipe-flow-status size-3.5 shrink-0" :class="[`is-${stepTone(step.id)}`, { 'flow-spinner': state(step.id)?.status === 'running' }]" aria-hidden="true" />
            <span class="recipe-flow-status font-medium" :class="`is-${stepTone(step.id)}`">{{ stateLabel(step.id) }}</span>
            <span v-if="rowsText(state(step.id))" class="ml-auto tabular-nums">{{ rowsText(state(step.id)) }}</span>
            <span v-if="state(step.id)?.report?.metrics?.match_rate !== undefined">匹配 {{ percent(state(step.id)!.report!.metrics!.match_rate as number, 0) }}</span>
          </span>
          <span v-if="!compact && state(step.id)?.error" class="mt-1.5 line-clamp-2 text-[11px] leading-snug text-error" :title="state(step.id)!.error">
            {{ state(step.id)!.error }}
          </span>
        </button>
      </template>

      <div class="recipe-flow-connector flex w-9 shrink-0 items-center" :class="`is-${outputTone}`" aria-hidden="true">
        <svg width="36" height="12" viewBox="0 0 36 12">
          <line class="flow-line" x1="2" y1="6" x2="30" y2="6" />
          <path d="M28 2l5 4-5 4" />
        </svg>
      </div>
      <div class="flex flex-col justify-center gap-2">
        <button
          v-for="file in outputs"
          :key="file.key"
          type="button"
          class="recipe-flow-file recipe-flow-output flex items-center gap-2 rounded-xl border border-transparent bg-ink py-1.5 pl-1.5 pr-3 text-left text-white"
          :class="[`is-${outputTone}`, { 'is-selected': selectedFileKey === file.key }]"
          :aria-label="fileLabel(file)"
          :aria-pressed="selectedFileKey === file.key"
          @click="emit('selectFile', file)"
        >
          <span class="flex size-[26px] shrink-0 items-center justify-center rounded-lg" :class="isOutputFolderNode(file) ? 'bg-[#fff5db]/20 text-[#ffd77a]' : 'bg-white/14'">
            <Folder v-if="isOutputFolderNode(file)" class="size-4" aria-hidden="true" />
            <RecipeIcon v-else kind="output" :size="16" bare />
          </span>
          <span class="min-w-0 leading-tight">
            <span class="recipe-flow-file-name block text-[13px] font-medium">{{ file.name }}</span>
            <span v-if="!compact && outputSubtitle(file)" class="mt-0.5 block text-[11px] text-white/70">{{ outputSubtitle(file) }}</span>
          </span>
        </button>
      </div>
    </div>
  </div>

  <div v-else class="recipe-flow-canvas recipe-flow-vertical" :class="{ 'recipe-flow-compact': compact }" role="group" aria-label="处理流程图">
    <div class="space-y-2 pl-8">
      <button
        v-for="file in inputs"
        :key="file.key"
        type="button"
        class="recipe-flow-file recipe-flow-input flex w-full items-center gap-2 rounded-xl border border-line bg-white px-3 py-2 text-left"
        :class="{ 'is-selected': selectedFileKey === file.key }"
        :aria-label="fileLabel(file)"
        :aria-pressed="selectedFileKey === file.key"
        @click="emit('selectFile', file)"
      >
        <span class="recipe-flow-file-icon flex size-[26px] shrink-0 items-center justify-center rounded-lg bg-paper"><Sheet class="size-4 text-[#4a4743]" /></span>
        <span class="min-w-0 leading-tight">
          <span class="recipe-flow-file-name block text-[13px] font-medium">{{ file.name }}</span>
        </span>
      </button>
    </div>
    <div v-if="flow.steps.length" class="recipe-flow-connector recipe-flow-connector-vertical ml-2" :class="`is-${inputTone}`" aria-hidden="true">
      <svg width="12" height="26" viewBox="0 0 12 26"><line class="flow-line" x1="6" y1="0" x2="6" y2="21" /><path d="M2 19l4 5 4-5" /></svg>
    </div>
    <ol class="pl-1">
      <li v-for="(step, index) in flow.steps" :key="step.id" class="relative flex gap-3">
        <div class="flex w-6 shrink-0 flex-col items-center">
          <span class="recipe-flow-number z-10 flex size-6 shrink-0 items-center justify-center rounded-full border border-line bg-white text-[11px] font-semibold text-faint" :class="`is-${stepTone(step.id)}`" aria-hidden="true">
            <component :is="stateIcon(step.id)" v-if="stateIcon(step.id)" class="size-3.5" :class="{ 'flow-spinner': state(step.id)?.status === 'running' }" />
            <template v-else>{{ step.id }}</template>
          </span>
          <div v-if="index < flow.steps.length - 1" class="recipe-flow-connector recipe-flow-connector-vertical min-h-5 flex-1" :class="`is-${stepTone(flow.steps[index + 1]!.id)}`" aria-hidden="true">
            <svg width="12" height="100%" preserveAspectRatio="none" viewBox="0 0 12 28"><line class="flow-line" x1="6" y1="0" x2="6" y2="28" /></svg>
          </div>
        </div>
        <button
          type="button"
          class="recipe-flow-step recipe-flow-step-vertical mb-3 flex min-w-0 flex-1 flex-col rounded-xl border border-line bg-white px-3 py-2 text-left"
          :class="[`is-${stepTone(step.id)}`, { 'is-selected': activeStep === step.id }]"
          :data-flow-step="step.id"
          :aria-label="stepLabel(step)"
          :aria-pressed="activeStep === step.id"
          @click="emit('select', step.id)"
        >
          <span class="flex w-full min-w-0 items-center gap-1.5">
            <span class="min-w-0 break-words text-[13px] font-medium" :title="step.name">{{ recipeStepTitle(step) }}</span>
            <span class="tag ml-auto shrink-0">{{ recipeToolLabel(step) }}</span>
          </span>
          <span class="mt-1 line-clamp-2 text-xs text-mute">{{ step.description }}</span>
          <span v-if="state(step.id)" class="recipe-flow-status mt-1 flex flex-wrap items-center gap-x-2 text-[11px]" :class="`is-${stepTone(step.id)}`">
            <span>{{ stateLabel(step.id) }}</span><span v-if="rowsText(state(step.id))">{{ rowsText(state(step.id)) }}</span>
          </span>
          <span v-if="state(step.id)?.error" class="mt-1 line-clamp-2 text-[11px] text-error">{{ state(step.id)!.error }}</span>
        </button>
      </li>
    </ol>
    <div class="recipe-flow-connector recipe-flow-connector-vertical ml-2" :class="[`is-${outputTone}`, { '-mt-3': flow.steps.length }]" aria-hidden="true">
      <svg width="12" height="26" viewBox="0 0 12 26"><line class="flow-line" x1="6" y1="0" x2="6" y2="21" /><path d="M2 19l4 5 4-5" /></svg>
    </div>
    <div class="space-y-2 pl-8">
      <button
        v-for="file in outputs"
        :key="file.key"
        type="button"
        class="recipe-flow-file recipe-flow-output flex w-full items-center gap-2 rounded-xl border border-transparent bg-ink px-3 py-2 text-left text-white"
        :class="[`is-${outputTone}`, { 'is-selected': selectedFileKey === file.key }]"
        :aria-label="fileLabel(file)"
        :aria-pressed="selectedFileKey === file.key"
        @click="emit('selectFile', file)"
      >
        <span class="flex size-[26px] shrink-0 items-center justify-center rounded-lg" :class="isOutputFolderNode(file) ? 'bg-[#fff5db]/20 text-[#ffd77a]' : 'bg-white/14'">
          <Folder v-if="isOutputFolderNode(file)" class="size-4" aria-hidden="true" />
          <RecipeIcon v-else kind="output" :size="16" bare />
        </span>
        <span class="min-w-0 leading-tight">
          <span class="recipe-flow-file-name block text-[13px] font-medium">{{ file.name }}</span>
          <span v-if="!compact && outputSubtitle(file)" class="mt-0.5 block text-[11px] text-white/70">{{ outputSubtitle(file) }}</span>
        </span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.recipe-flow-row { width: max-content; margin-inline: auto; }
.recipe-flow-file, .recipe-flow-step { cursor: pointer; transition: border-color .25s ease, background-color .25s ease, box-shadow .25s ease; }
.recipe-flow-file:focus-visible, .recipe-flow-step:focus-visible, .recipe-flow-canvas:focus-visible { outline: 2px solid var(--color-ink); outline-offset: 3px; }
.recipe-flow-file-name { overflow-wrap: anywhere; }
.recipe-flow-connector { color: #ccc9c2; }
.recipe-flow-connector svg { overflow: visible; }
.recipe-flow-connector line, .recipe-flow-connector path { fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; vector-effect: non-scaling-stroke; }
.recipe-flow-connector.is-pending .flow-line { stroke-dasharray: 3 4; }
.recipe-flow-connector.is-active { color: var(--color-info); }
.recipe-flow-connector.is-active .flow-line { stroke-dasharray: 4 4; animation: flow-travel .8s linear infinite; }
.recipe-flow-connector.is-completed { color: #22a16a; }
.recipe-flow-connector.is-warning { color: #c58a13; }
.recipe-flow-connector.is-failed { color: #ef4444; }
.recipe-flow-connector-vertical { display: flex; width: 12px; justify-content: center; }
.recipe-flow-status.is-active { color: var(--color-info); }
.recipe-flow-status.is-completed { color: #169b61; }
.recipe-flow-status.is-warning { color: #bc8314; }
.recipe-flow-status.is-failed { color: #ef4444; }
.recipe-flow-number.is-active { border-color: var(--color-info); background: #eef4ff; color: var(--color-info); }
.recipe-flow-number.is-completed { border-color: #1fa463; background: #e9f8f0; color: #169b61; }
.recipe-flow-number.is-warning { border-color: #e1b04f; background: #fff8e9; color: #bc8314; }
.recipe-flow-number.is-failed { border-color: #ef4444; background: #fff1f1; color: #ef4444; }
.recipe-flow-compact { padding: 6px 2px 10px; }
.recipe-flow-compact .recipe-flow-row { align-items: center; gap: 0; min-width: max-content; }
.recipe-flow-compact .recipe-flow-step:not(.recipe-flow-step-vertical) { width: 76px; min-height: 102px; flex-shrink: 0; align-items: center; justify-content: center; padding: 12px 7px; border-color: transparent; background: #f8f8fc; text-align: center; box-shadow: 0 2px 8px #34345205; }
.recipe-flow-compact .recipe-flow-step:hover { background: #f0effb; }
.recipe-flow-compact .recipe-flow-step-art { justify-content: center; }
.recipe-flow-compact .recipe-flow-step-name { width: 100%; margin-top: 9px; overflow-wrap: anywhere; font-size: 12px; font-weight: 500; line-height: 1.5; }
.recipe-flow-compact .recipe-flow-connector:not(.recipe-flow-connector-vertical) { width: 20px; flex: 0 0 20px; }
.recipe-flow-compact .recipe-flow-connector:not(.recipe-flow-connector-vertical) svg { width: 20px; }
.recipe-flow-compact .recipe-flow-input, .recipe-flow-compact .recipe-flow-output { width: 88px; min-height: 50px; justify-content: flex-start; gap: 5px; border-color: transparent; padding: 7px 5px; background: #f5f8f7; color: #495c53; }
.recipe-flow-compact .recipe-flow-output { background: #faf6f1; color: #7c6246; }
.recipe-flow-compact .recipe-flow-input > svg, .recipe-flow-compact .recipe-flow-output > span:first-child { flex-shrink: 0; }
.recipe-flow-compact .recipe-flow-file-name { font-size: 11px; line-height: 1.5; }
.recipe-flow-vertical.recipe-flow-compact .recipe-flow-file { width: 100%; }
.recipe-flow-step.is-active, .recipe-flow-file.is-active { border-color: var(--color-info); animation: flow-node-pulse 1.8s ease-in-out infinite; }
.recipe-flow-step.is-completed { border-color: #9fd8b9; }
.recipe-flow-output.is-completed { box-shadow: 0 0 0 2px rgba(34, 181, 115, 0.28), 0 10px 22px -12px rgba(11, 11, 12, 0.42); }
.recipe-flow-step.is-warning { border-color: #e5c273; }
.recipe-flow-step.is-failed, .recipe-flow-file.is-failed { border-color: #ef7b7b; }
.recipe-flow-step.is-selected, .recipe-flow-file.is-selected { border-color: var(--color-ink); box-shadow: 0 0 0 2px rgba(24, 24, 27, 0.14); }
/* 悬浮：只让边框颜色渐变加深，不位移、不加阴影（流程图外层会裁剪溢出的内容）。放在各状态之后，按状态各给一条。 */
.recipe-flow-step:hover, .recipe-flow-input:hover { border-color: #c9c6be; }
.recipe-flow-step.is-completed:hover { border-color: #5db98a; }
.recipe-flow-step.is-warning:hover { border-color: #d9a43a; }
.recipe-flow-step.is-failed:hover, .recipe-flow-file.is-failed:hover { border-color: #e65b5b; }
.recipe-flow-step.is-active:hover { border-color: var(--color-info); }
.recipe-flow-step.is-selected:hover, .recipe-flow-file.is-selected:hover { border-color: var(--color-ink); }
.recipe-flow-output:hover { background-color: #26262b; }
.flow-spinner { animation: flow-spin 1s linear infinite; }
@keyframes flow-travel { to { stroke-dashoffset: -16; } }
@keyframes flow-spin { to { transform: rotate(360deg); } }
@keyframes flow-node-pulse { 0%, 100% { box-shadow: 0 0 0 1px rgba(47, 123, 255, 0.16); } 50% { box-shadow: 0 0 0 4px rgba(47, 123, 255, 0.24); } }
@media (prefers-reduced-motion: reduce) {
  .recipe-flow-step, .recipe-flow-file, .recipe-flow-connector .flow-line, .flow-spinner { animation: none !important; transition: none !important; }
}
</style>
