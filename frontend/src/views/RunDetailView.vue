<script setup lang="ts">
/**
 * 运行执行详情页（/runs/:runId）：面向需要排查慢任务、查看实时步骤进度、阶段耗时、
 * 沙箱输出日志与完整事件时间线的深度视图；普通用户仍使用简洁的弹窗视图。
 */
import {
  Activity,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleX,
  Clock,
  Copy,
  Cpu,
  Download,
  Eye,
  FileArchive,
  FileSpreadsheet,
  HardDrive,
  LoaderCircle,
  RefreshCw,
  Search,
  Sheet,
  Square,
  Table2,
  Terminal,
  Trash2,
  TriangleAlert,
  Wrench,
  X,
} from '@lucide/vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { fileApi, runApi } from '@/api'
import { errorText } from '@/api/http'
import type { StreamHandle } from '@/api/sse'
import type {
  AgentEvent,
  RunDetail,
  RunExecutionMeta,
  RunLiveState,
  RunLiveStepProgress,
  RunTimelineEntry,
  StepReport,
} from '@/api/types'
import MascotLoader from '@/components/brand/MascotLoader.vue'
import RunStatusMascot from '@/components/brand/RunStatusMascot.vue'
import OutputFolderCard from '@/components/common/OutputFolderCard.vue'
import StatusPill from '@/components/common/StatusPill.vue'
import TableViewer from '@/components/common/TableViewer.vue'
import StepDetail from '@/components/recipe/StepDetail.vue'
import { duration } from '@/composables/chatModel'
import { inferOutputFolderName, OUTPUT_FOLDER_THRESHOLD, runDeliveryFiles } from '@/composables/deliveryFiles'
import { isArchiveFile } from '@/composables/filePresentation'
import { recipeToolLabel } from '@/composables/recipeTools'
import { useConfirm } from '@/composables/useConfirm'
import { useFilePreview } from '@/composables/useFilePreview'
import { useToast } from '@/composables/useToast'

const props = defineProps<{ runId: string }>()
const route = useRoute()
const router = useRouter()
const toast = useToast()
const { confirmDelete } = useConfirm()
const openFilePreview = useFilePreview()

type TabKey = 'steps' | 'logs' | 'files'
const TABS: { key: TabKey; label: string }[] = [
  { key: 'steps', label: '处理节点' },
  { key: 'logs', label: '运行日志与时间线' },
  { key: 'files', label: '输入输出与校验' },
]
const tabFromRoute = (): TabKey => TABS.find((t) => t.key === route.query.tab)?.key ?? 'steps'
const tab = ref<TabKey>(tabFromRoute())
watch(() => route.query.tab, () => { tab.value = tabFromRoute() })
function setTab(next: TabKey) {
  tab.value = next
  void router.replace({ query: { ...route.query, tab: next === 'steps' ? undefined : next } })
}

// ---- 数据与实时状态 ----
const run = ref<RunDetail | null>(null)
const tables = ref<{ name: string; label: string; rows: number; cols: number; source: string }[]>([])
const live = ref<RunLiveState | null>(null)
const loading = ref(true)
const loadError = ref('')
const stopping = ref(false)
const copied = ref('')
const selectedStep = ref<StepReport | null>(null)
const viewingTable = ref<{ name: string; label: string } | null>(null)
const rerunning = ref(false)

// 实时流归并态（运行期间动态更新，结束后以数据库完整结果为准）
interface LiveStepItem {
  step_id: number
  name: string
  kind?: StepReport['kind']
  formula?: string
  formula_name?: string
  formula_kind?: string
  description?: string
  output?: string
  status: string
  duration_ms?: number
  started_elapsed_ms?: number
  rows_in?: Record<string, number>
  rows_out?: number
  warnings?: string[]
  error?: string
  attempts?: { attempt: number; formula?: string; error: string; explanation?: string }[]
  repairs?: { attempt: number; status: string; explanation?: string }[]
  report?: StepReport
}

const liveStage = ref('')
const liveStageMessage = ref('')
const liveSteps = ref<LiveStepItem[]>([])
const liveInputs = ref<{ alias: string; filename?: string; sheet?: string | null; rows?: number; columns?: number; warnings?: string[] }[]>([])
const activeStepProgress = ref<RunLiveStepProgress | null>(null)
const liveTimeline = ref<RunTimelineEntry[]>([])
const liveTimings = ref<Record<string, number>>({})
const liveMeta = ref<RunExecutionMeta>({})
const streamConnected = ref(false)
const nowTick = ref(Date.now())

let mounted = true
let loadSeq = 0
let streamHandle: StreamHandle | null = null
let reconnectTimer: ReturnType<typeof setTimeout> | undefined
let tickTimer: ReturnType<typeof setInterval> | undefined

const isRunning = computed(() => run.value?.status === 'running' || Boolean(live.value?.running))

function stopStream() {
  if (reconnectTimer !== undefined) {
    clearTimeout(reconnectTimer)
    reconnectTimer = undefined
  }
  streamHandle?.abort()
  streamHandle = null
  streamConnected.value = false
}

function hydrateFromLive(snapshot: RunLiveState | null | undefined) {
  if (!snapshot) return
  live.value = snapshot
  if (snapshot.stage) liveStage.value = snapshot.stage
  if (snapshot.stage_message) liveStageMessage.value = snapshot.stage_message
  if (snapshot.active_step_progress !== undefined) activeStepProgress.value = snapshot.active_step_progress
  if (snapshot.stage_timings) liveTimings.value = { ...snapshot.stage_timings }
  if (snapshot.execution_meta) liveMeta.value = { ...snapshot.execution_meta }
  if (snapshot.inputs?.length) liveInputs.value = [...snapshot.inputs]
  if (snapshot.timeline?.length) liveTimeline.value = [...snapshot.timeline]
  if (snapshot.steps?.length) {
    liveSteps.value = snapshot.steps.map((s) => ({
      step_id: Number(s.step_id ?? 0),
      name: String(s.name ?? ''),
      kind: s.kind,
      formula: s.formula,
      formula_name: s.formula_name,
      formula_kind: s.formula_kind,
      description: s.description,
      output: s.output,
      status: s.status || 'pending',
      duration_ms: s.duration_ms,
      rows_out: s.rows_out,
      warnings: s.warnings,
      error: s.error,
    }))
  }
}

function pushTimeline(entry: RunTimelineEntry) {
  liveTimeline.value.push(entry)
  if (liveTimeline.value.length > 500) liveTimeline.value.splice(0, liveTimeline.value.length - 500)
}

function applyStreamEvent(raw: AgentEvent) {
  if (raw.type === 'stream_snapshot' && Array.isArray(raw.events)) {
    // 使用后端完整快照重建，避免与 live snapshot 重复堆积时间线
    liveTimeline.value = []
    liveInputs.value = []
    for (const inner of raw.events as AgentEvent[]) applyStreamEvent(inner)
    return
  }
  const ts = typeof raw.ts === 'string' ? raw.ts : new Date().toISOString()
  const elapsedMs = typeof raw.elapsed_ms === 'number' ? raw.elapsed_ms : elapsedTotalMs.value
  const findStep = (id: number) => liveSteps.value.find((s) => s.step_id === id)

  switch (raw.type) {
    case 'run_created':
      liveStage.value = 'starting'
      liveStageMessage.value = '正在初始化执行环境…'
      if (Array.isArray(raw.steps) && !liveSteps.value.length) {
        liveSteps.value = raw.steps.map((s: Record<string, unknown>) => ({
          step_id: Number(s.step_id ?? s.id ?? 0),
          name: String(s.name ?? ''),
          kind: s.kind as StepReport['kind'],
          formula: String(s.formula ?? ''),
          formula_name: String(s.formula_name ?? s.formula ?? ''),
          description: String(s.description ?? ''),
          output: String(s.output ?? ''),
          status: 'pending',
          repairs: [],
        }))
      }
      pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'stage', level: 'info', title: '开始执行流程' })
      break
    case 'recipe_run_start':
      if (Array.isArray(raw.recipe?.steps)) {
        liveSteps.value = raw.recipe.steps.map((s: Record<string, unknown>) => ({
          step_id: Number(s.id ?? s.step_id ?? 0),
          name: String(s.name ?? ''),
          kind: s.kind as StepReport['kind'],
          formula: String(s.formula ?? ''),
          formula_name: String(s.formula_name ?? s.formula ?? ''),
          formula_kind: String(s.formula_kind ?? ''),
          description: String(s.description ?? ''),
          output: String(s.output ?? ''),
          status: raw.start_step && Number(s.id ?? 0) < Number(raw.start_step) ? 'success' : 'pending',
          repairs: [],
        }))
      }
      break
    case 'run_stage':
      liveStage.value = String(raw.stage ?? liveStage.value)
      if (raw.message) liveStageMessage.value = String(raw.message)
      if (raw.stage === 'preparing_privacy') liveMeta.value = { ...liveMeta.value, used_privacy_prep: true }
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: raw.stage === 'preparing_privacy' ? 'privacy' : 'stage',
        level: 'info',
        title: String(raw.message || raw.stage || '阶段切换'),
        detail: raw.detail,
      })
      break
    case 'activity':
      if (raw.text) {
        liveStageMessage.value = String(raw.text)
        pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'activity', level: 'info', title: String(raw.text) })
      }
      break
    case 'recipe_thinking':
      if (raw.message) {
        liveStageMessage.value = String(raw.message)
        liveMeta.value = { ...liveMeta.value, used_ai: true }
        pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'ai', level: 'info', title: String(raw.message) })
      }
      break
    case 'recipe_input': {
      const info = {
        alias: String(raw.alias ?? ''),
        filename: String(raw.filename ?? ''),
        sheet: raw.sheet ?? null,
        rows: Number(raw.rows ?? 0),
        columns: Array.isArray(raw.columns) ? raw.columns.length : 0,
        warnings: Array.isArray(raw.warnings) ? raw.warnings : [],
      }
      liveInputs.value = [...liveInputs.value.filter((i) => i.alias !== info.alias), info]
      const suffix = info.columns ? `（${info.rows.toLocaleString()} 行 × ${info.columns} 列）` : ''
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'input',
        level: info.warnings.length ? 'warning' : 'info',
        title: `已载入输入「${info.filename || info.alias}」${info.sheet ? ` · ${info.sheet}` : ''}${suffix}`,
        detail: raw,
      })
      break
    }
    case 'recipe_step_start': {
      const sid = Number(raw.step_id ?? 0)
      const name = String(raw.name ?? `第 ${sid} 步`)
      liveStage.value = 'running_step'
      liveStageMessage.value = `正在执行第 ${sid} 步「${name}」…`
      activeStepProgress.value = { step_id: sid, name, phase: 'running', elapsed_ms: 0 }
      const step = findStep(sid)
      if (step) {
        step.status = 'running'
        step.started_elapsed_ms = elapsedMs
        if (raw.formula_name) step.formula_name = String(raw.formula_name)
      } else {
        liveSteps.value.push({
          step_id: sid, name, kind: raw.kind, formula: raw.formula, formula_name: raw.formula_name,
          description: raw.description, status: 'running', started_elapsed_ms: elapsedMs, repairs: [],
        })
      }
      pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'step_start', level: 'info', title: `开始执行第 ${sid} 步「${name}」` })
      break
    }
    case 'recipe_step_progress': {
      const sid = Number(raw.step_id ?? 0)
      activeStepProgress.value = {
        step_id: sid,
        name: String(raw.name ?? ''),
        phase: raw.phase,
        elapsed_ms: raw.elapsed_ms,
        output_file_count: raw.output_file_count,
        rss_mb: raw.rss_mb,
        done: raw.done,
        total: raw.total,
        filename: raw.filename,
        stdout_tail: raw.stdout_tail,
        stderr_tail: raw.stderr_tail,
      }
      if (raw.phase === 'validating_outputs' && raw.total) {
        liveStageMessage.value = `第 ${sid} 步脚本已完成，正在校验生成文件（${raw.done}/${raw.total}）…`
      } else if (raw.output_file_count) {
        liveStageMessage.value = `第 ${sid} 步「${raw.name || ''}」执行中（已生成 ${raw.output_file_count} 个文件）…`
      }
      break
    }
    case 'recipe_step_error': {
      const sid = Number(raw.step_id ?? 0)
      const step = findStep(sid)
      if (step) {
        step.status = 'repairing'
        step.error = String(raw.error ?? '')
      }
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'step_error',
        level: 'error',
        title: `第 ${sid} 步第 ${raw.attempt ?? 1} 次执行出错：${String(raw.error ?? '').slice(0, 200)}`,
        detail: { step_id: sid, attempt: raw.attempt, error: raw.error },
      })
      break
    }
    case 'recipe_repair': {
      const sid = Number(raw.step_id ?? 0)
      const step = findStep(sid)
      if (step) {
        ;(step.repairs ??= []).push({ attempt: Number(raw.attempt ?? 1), status: String(raw.status ?? ''), explanation: raw.explanation })
        if (raw.status === 'gave_up') step.status = 'failed'
      }
      if (raw.status === 'trying') {
        liveStage.value = 'repairing'
        liveStageMessage.value = `第 ${sid} 步出错，正在调用 AI 进行第 ${raw.attempt ?? 1} 次自动修复…`
        liveMeta.value = {
          ...liveMeta.value,
          used_ai: true,
          mode: liveMeta.value.mode === 'local_recorded' ? 'ai_repaired' : liveMeta.value.mode,
          repair_attempts: (liveMeta.value.repair_attempts ?? 0) + 1,
        }
        pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'repair', level: 'warning', title: `启动第 ${sid} 步第 ${raw.attempt ?? 1} 次 AI 自动修复` })
      } else if (raw.status === 'retry') {
        pushTimeline({
          ts,
          elapsed_ms: elapsedMs,
          kind: 'repair',
          level: 'info',
          title: `第 ${sid} 步第 ${raw.attempt ?? 1} 次修复方案已生成，正在重新执行`,
          detail: raw.explanation ? { explanation: raw.explanation } : undefined,
        })
      } else if (raw.status === 'gave_up') {
        pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'repair', level: 'error', title: `第 ${sid} 步自动修复未成功，停止重试` })
      }
      break
    }
    case 'recipe_step_done': {
      const sid = Number(raw.step_id ?? 0)
      activeStepProgress.value = null
      const step = findStep(sid)
      const report = raw as unknown as StepReport
      if (step) {
        step.status = String(raw.status ?? 'success')
        step.duration_ms = Number(raw.duration_ms ?? 0)
        step.rows_in = raw.rows_in
        step.rows_out = raw.rows_out
        step.warnings = raw.warnings
        step.attempts = raw.attempts
        step.report = report
      } else {
        liveSteps.value.push({
          step_id: sid, name: String(raw.name ?? ''), kind: raw.kind, formula: raw.formula,
          formula_name: raw.formula_name, formula_kind: raw.formula_kind, description: raw.description,
          output: raw.output, status: String(raw.status ?? 'success'), duration_ms: Number(raw.duration_ms ?? 0),
          rows_in: raw.rows_in, rows_out: raw.rows_out, warnings: raw.warnings, attempts: raw.attempts, report,
        })
      }
      const dur = Number(raw.duration_ms ?? 0)
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'step_done',
        level: raw.status === 'warning' ? 'warning' : 'info',
        title: `第 ${sid} 步「${raw.name ?? ''}」完成（耗时 ${duration(dur) || '<1ms'}）`,
        detail: { step_id: sid, status: raw.status, duration_ms: dur, rows_out: raw.rows_out },
      })
      break
    }
    case 'recipe_validation': {
      const rep = raw.report || {}
      const vstatus = String(rep.status || 'pass')
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'validation',
        level: vstatus === 'fail' || vstatus === 'not_evaluated' ? 'error' : vstatus === 'warn' ? 'warning' : 'info',
        title: `结果校验：${rep.summary || vstatus}`,
        detail: rep,
      })
      break
    }
    case 'error':
      pushTimeline({ ts, elapsed_ms: elapsedMs, kind: 'error', level: 'error', title: String(raw.content || '执行出错') })
      break
    case 'recipe_saved':
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'recipe_saved',
        level: 'info',
        title: raw.overwritten
          ? `自动修复已直接覆盖原流程/脚本（v${raw.version ?? ''}）`
          : `自动修复已更新至流程 v${raw.version ?? ''}`,
        detail: { recipe_id: raw.recipe_id, version: raw.version, overwritten: Boolean(raw.overwritten) },
      })
      break
    case 'recipe_run_done': {
      activeStepProgress.value = null
      liveStage.value = 'finished'
      if (raw.report?.stage_timings) liveTimings.value = { ...liveTimings.value, ...raw.report.stage_timings }
      const st = String(raw.status || '')
      pushTimeline({
        ts,
        elapsed_ms: elapsedMs,
        kind: 'run_done',
        level: ['failed', 'escalated'].includes(st) ? 'error' : st === 'warning' ? 'warning' : 'info',
        title: `流程执行结束（${st}）`,
      })
      break
    }
    case 'done':
      activeStepProgress.value = null
      live.value = null
      void load(true)
      break
  }

  if (autoScrollLogs.value && tab.value === 'logs') {
    void nextTick(() => {
      if (logBoxRef.value) logBoxRef.value.scrollTop = logBoxRef.value.scrollHeight
    })
  }
}

function connectStream(runId: string, lastEventId?: string | null) {
  stopStream()
  const handle = runApi.events(runId, applyStreamEvent, lastEventId, {
    onOpen: () => { streamConnected.value = true },
  })
  streamHandle = handle
  void handle.done
    .then(() => {
      if (!mounted || streamHandle !== handle) return
      streamHandle = null
      streamConnected.value = false
      void load(true)
    })
    .catch(() => {
      if (!mounted || streamHandle !== handle) return
      streamHandle = null
      streamConnected.value = false
      // 断线自动重连：先查一次状态，仍在运行则续传事件
      reconnectTimer = setTimeout(() => {
        if (!mounted) return
        void load(true, handle.getLastEventId())
      }, 2000)
    })
}

async function load(silent = false, resumeEventId?: string | null) {
  const seq = ++loadSeq
  if (!silent) {
    loading.value = true
    loadError.value = ''
  }
  try {
    const data = await runApi.get(props.runId)
    if (!mounted || seq !== loadSeq) return
    run.value = data.run
    tables.value = data.tables ?? []
    if (data.live?.running || data.run.status === 'running') {
      hydrateFromLive(data.live)
      if (!streamHandle) connectStream(props.runId, resumeEventId)
    } else {
      live.value = null
      activeStepProgress.value = null
      stopStream()
    }
  } catch (err) {
    if (!mounted || seq !== loadSeq) return
    const msg = errorText(err)
    if (!silent) loadError.value = msg
    else toast.error(msg)
  } finally {
    if (mounted && seq === loadSeq) loading.value = false
  }
}

async function stopExecution() {
  if (stopping.value || !run.value) return
  stopping.value = true
  try {
    const res = await runApi.stop(run.value.run_id)
    if (res.stopped) toast.success('已发送停止指令')
    else toast.info('当前任务已不在运行')
    await load(true)
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    stopping.value = false
  }
}

async function removeExecution() {
  if (!run.value || isRunning.value) return
  const runId = run.value.run_id
  const desc = outputFiles.value.length
    ? `本次执行产生的 ${outputFiles.value.length} 个输出文件和中间数据也会一起清理，客户原文件不受影响。此操作无法撤销。`
    : '本次运行的记录和中间数据会被删除，客户原文件不受影响。此操作无法撤销。'
  if (!await confirmDelete({
    title: '删除这条运行记录？',
    target: `${pageTitle.value}（${runId}）`,
    description: desc,
    confirmText: '删除记录',
    action: () => runApi.remove(runId),
  })) return
  stopStream()
  toast.success('已删除运行记录')
  void router.replace(backTo.value)
}

onMounted(() => {
  void load()
  tickTimer = setInterval(() => {
    if (isRunning.value) nowTick.value = Date.now()
  }, 1000)
})
onBeforeUnmount(() => {
  mounted = false
  loadSeq++
  stopStream()
  if (tickTimer !== undefined) clearInterval(tickTimer)
})
watch(() => props.runId, () => {
  stopStream()
  run.value = null
  live.value = null
  liveSteps.value = []
  liveInputs.value = []
  liveTimeline.value = []
  liveTimings.value = {}
  liveMeta.value = {}
  activeStepProgress.value = null
  selectedStep.value = null
  void load()
})

// ---- 派生展示数据 ----
const backTo = computed(() => {
  if (run.value?.customer_id && run.value?.recipe_id) {
    return { name: 'recipe', params: { id: run.value.customer_id, recipeId: run.value.recipe_id }, query: { tab: 'runs' } }
  }
  if (run.value?.customer_id) {
    return { name: 'customer', params: { id: run.value.customer_id } }
  }
  return { name: 'customers' }
})
const backLabel = computed(() => {
  if (run.value?.recipe_name) return `${run.value.customer_name ? `${run.value.customer_name} · ` : ''}${run.value.recipe_name}`
  if (run.value?.customer_name) return run.value.customer_name
  return '返回客户库'
})
const pageTitle = computed(() => run.value?.recipe_name || run.value?.request_text || '执行详情')

const startedAtText = computed(() => {
  if (!run.value?.created_at) return ''
  const d = new Date(run.value.created_at)
  if (Number.isNaN(d.getTime())) return run.value.created_at.replace('T', ' ').slice(0, 19)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
})

const elapsedTotalMs = computed(() => {
  if (!run.value) return 0
  if (!isRunning.value && run.value.duration_ms) return run.value.duration_ms
  const start = new Date(run.value.created_at).getTime()
  if (Number.isNaN(start)) return live.value?.elapsed_ms ?? 0
  return Math.max(0, nowTick.value - start)
})

function formatClock(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000))
  const h = Math.floor(totalSec / 3600)
  const m = Math.floor((totalSec % 3600) / 60)
  const s = totalSec % 60
  const p = (n: number) => String(n).padStart(2, '0')
  if (h > 0) return `${h}:${p(m)}:${p(s)}`
  return `${p(m)}:${p(s)}`
}

const STAGE_LABELS: Record<string, string> = {
  starting: '初始化',
  preparing_privacy: '脱敏保护',
  preparing_inputs: '准备脱敏副本',
  loading_inputs: '加载输入表',
  running_step: '执行处理节点',
  repairing: 'AI 自动修复',
  writing_outputs: '写出结果文件',
  validating: '结果校验',
  delivering_files: '整理交付文件',
  finished: '执行结束',
}
const currentStageLabel = computed(() => {
  if (!isRunning.value) return run.value?.status_label || '已结束'
  return STAGE_LABELS[liveStage.value] || '执行中'
})

const displaySteps = computed<LiveStepItem[]>(() => {
  const persisted = (run.value?.steps ?? []).filter((s) => s.step_id)
  if (!isRunning.value && persisted.length) {
    return persisted.map((step) => ({
      step_id: step.step_id,
      name: step.name,
      kind: step.kind,
      formula: step.formula,
      formula_name: step.formula_name,
      formula_kind: step.formula_kind,
      description: step.description,
      output: step.output,
      status: step.status || 'success',
      duration_ms: step.duration_ms,
      rows_in: step.rows_in,
      rows_out: step.rows_out,
      warnings: step.warnings,
      error: step.error,
      attempts: step.attempts,
      report: step,
    }))
  }
  if (liveSteps.value.length) return liveSteps.value
  return persisted.map((step) => ({
    step_id: step.step_id,
    name: step.name,
    kind: step.kind,
    formula: step.formula,
    formula_name: step.formula_name,
    formula_kind: step.formula_kind,
    description: step.description,
    output: step.output,
    status: step.status || 'success',
    duration_ms: step.duration_ms,
    rows_in: step.rows_in,
    rows_out: step.rows_out,
    warnings: step.warnings,
    error: step.error,
    attempts: step.attempts,
    report: step,
  }))
})

const finishedStepCount = computed(() =>
  displaySteps.value.filter((s) => ['success', 'repaired', 'warning', 'failed'].includes(s.status)).length,
)

const executionMeta = computed<RunExecutionMeta>(() => ({
  ...(run.value?.validation?.execution_meta ?? {}),
  ...liveMeta.value,
}))

const executionModeInfo = computed(() => {
  const meta = executionMeta.value
  if (meta.mode === 'ai_logic' || (meta.logic_steps ?? 0) > 0) {
    return { label: '含 AI 动态逻辑', tone: 'info', sub: `${meta.logic_steps || 1} 个逻辑描述步骤（每次调用模型）` }
  }
  if (meta.mode === 'ai_repaired' || (meta.repair_attempts ?? 0) > 0) {
    return { label: '触发 AI 自动修复', tone: 'warn', sub: `已尝试自动修复 ${meta.repair_attempts || 1} 次` }
  }
  if (meta.used_ai) {
    return { label: '调用了 AI', tone: 'info', sub: meta.used_privacy_prep ? '已先完成脱敏保护' : '模型参与执行' }
  }
  return { label: '纯本机录制流程', tone: 'success', sub: '直接本地执行，未调用 AI 与前置脱敏' }
})

const TIMING_LABELS: { key: string; label: string; color: string }[] = [
  { key: 'privacy_ms', label: '脱敏保护', color: '#8b5cf6' },
  { key: 'mask_files_ms', label: '脱敏副本', color: '#a78bfa' },
  { key: 'load_inputs_ms', label: '读取输入', color: '#3b82f6' },
  { key: 'steps_ms', label: '节点执行', color: '#14141c' },
  { key: 'write_outputs_ms', label: '写出结果', color: '#10b981' },
  { key: 'validate_ms', label: '结果校验', color: '#f59e0b' },
  { key: 'deliver_files_ms', label: '整理交付', color: '#06b6d4' },
]
const stageTimingItems = computed(() => {
  const merged = { ...(run.value?.validation?.stage_timings ?? {}), ...liveTimings.value }
  const items = TIMING_LABELS
    .map((item) => ({ ...item, ms: Number(merged[item.key] ?? 0) }))
    .filter((item) => item.ms > 0)
  const total = items.reduce((acc, item) => acc + item.ms, 0) || 1
  return items.map((item) => ({ ...item, pct: Math.max(2, Math.round((item.ms / total) * 100)) }))
})

const progressPercent = computed(() => {
  if (!isRunning.value) return 100
  if (activeStepProgress.value?.phase === 'validating_outputs' && activeStepProgress.value.total) {
    return Math.min(98, Math.round(((activeStepProgress.value.done ?? 0) / activeStepProgress.value.total) * 100))
  }
  const total = displaySteps.value.length
  if (!total) return 15
  const done = finishedStepCount.value
  const hasActive = displaySteps.value.some((s) => s.status === 'running' || s.status === 'repairing')
  return Math.min(95, Math.max(8, Math.round(((done + (hasActive ? 0.35 : 0)) / total) * 100)))
})

const bannerTone = computed<'running' | 'success' | 'warning' | 'error'>(() => {
  if (isRunning.value) return 'running'
  const st = run.value?.status ?? ''
  if (['failed', 'escalated'].includes(st)) return 'error'
  if (['warning', 'cancelled', 'interrupted', 'incomplete'].includes(st)) return 'warning'
  return 'success'
})

const bannerTitle = computed(() => {
  if (isRunning.value) return liveStageMessage.value || '正在执行流程…'
  const st = run.value?.status ?? ''
  if (st === 'success') return '执行成功'
  if (st === 'warning') return '执行完成，存在提示'
  if (st === 'escalated') return '执行失败，需要人工处理'
  if (st === 'cancelled') return '已手动停止执行'
  if (st === 'interrupted') return '执行已中断'
  if (st === 'failed') return '执行失败'
  return run.value?.status_label || '执行记录'
})

// ---- 日志与时间线过滤 ----
type LogFilter = 'all' | 'stages' | 'steps' | 'ai' | 'errors'
const logFilter = ref<LogFilter>('all')
const logQuery = ref('')
const autoScrollLogs = ref(true)
const expandedLogs = ref<Record<number, boolean>>({})
const logBoxRef = ref<HTMLElement | null>(null)

const allTimeline = computed<RunTimelineEntry[]>(() => {
  if (liveTimeline.value.length) return liveTimeline.value
  return run.value?.validation?.timeline ?? []
})

const filteredTimeline = computed(() => {
  const q = logQuery.value.trim().toLowerCase()
  return allTimeline.value.filter((entry) => {
    if (logFilter.value === 'stages' && !['stage', 'input', 'validation', 'recipe_saved', 'run_done'].includes(entry.kind)) return false
    if (logFilter.value === 'steps' && !['step_start', 'step_done', 'step_error'].includes(entry.kind)) return false
    if (logFilter.value === 'ai' && !['ai', 'repair', 'privacy'].includes(entry.kind)) return false
    if (logFilter.value === 'errors' && entry.level === 'info') return false
    if (!q) return true
    return entry.title.toLowerCase().includes(q)
      || entry.kind.toLowerCase().includes(q)
      || (entry.detail ? JSON.stringify(entry.detail).toLowerCase().includes(q) : false)
  })
})

const stepLogsList = computed(() =>
  displaySteps.value
    .map((s) => ({
      step_id: s.step_id,
      name: s.name,
      stdout: s.report?.stdout || (activeStepProgress.value?.step_id === s.step_id ? activeStepProgress.value.stdout_tail : '') || '',
      stderr: s.report?.stderr || (activeStepProgress.value?.step_id === s.step_id ? activeStepProgress.value.stderr_tail : '') || '',
    }))
    .filter((item) => item.stdout || item.stderr),
)

// ---- 输入输出与校验 ----
const inputInfos = computed(() => {
  const runtimeInputs = run.value?.validation?.inputs ?? []
  const fileInputs = run.value?.input_files ?? []
  if (runtimeInputs.length) {
    return runtimeInputs.map((item) => ({
      alias: item.alias,
      filename: item.filename || fileInputs.find((f) => f.file_id === item.file_id)?.filename || item.alias,
      fileId: item.file_id || fileInputs.find((f) => f.filename === item.filename)?.file_id || '',
      sheet: item.sheet || '',
      rows: item.rows,
      cols: Array.isArray(item.columns) ? item.columns.length : undefined,
      renames: item.renames ?? {},
      warnings: item.warnings ?? [],
    }))
  }
  if (liveInputs.value.length) {
    return liveInputs.value.map((item) => ({
      alias: item.alias,
      filename: item.filename || item.alias,
      fileId: fileInputs.find((f) => f.filename === item.filename)?.file_id || '',
      sheet: item.sheet || '',
      rows: item.rows,
      cols: item.columns,
      renames: {} as Record<string, string>,
      warnings: item.warnings ?? [],
    }))
  }
  return fileInputs.map((f) => ({
    alias: f.filename,
    filename: f.filename,
    fileId: f.file_id,
    sheet: '',
    rows: undefined as number | undefined,
    cols: undefined as number | undefined,
    renames: {} as Record<string, string>,
    warnings: [] as string[],
  }))
})

const outputFiles = computed(() => runDeliveryFiles(run.value))
const outputFolderItems = computed(() => outputFiles.value.map((file) => ({
  file_id: file.id,
  filename: file.name,
  download_url: fileApi.downloadUrl(file.id),
})))
const outputFolderName = computed(() => inferOutputFolderName(outputFolderItems.value, `${pageTitle.value}_输出结果`))
const downloadingZip = ref(false)
async function downloadAllOutputs() {
  if (downloadingZip.value || outputFiles.value.length < 2) return
  downloadingZip.value = true
  try {
    await fileApi.downloadZip(outputFiles.value.map((f) => f.id), `${outputFolderName.value}_${outputFiles.value.length}个文件.zip`)
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    downloadingZip.value = false
  }
}

const checks = computed(() => run.value?.validation?.checks ?? [])
const failedChecks = computed(() => checks.value.filter((c) => c.status === 'fail' || c.status === 'warn'))

const STEP_STATUS_TEXT: Record<string, string> = {
  pending: '等待中',
  running: '执行中',
  repairing: 'AI 修复中',
  success: '已完成',
  repaired: '已自动修复',
  warning: '有提示',
  failed: '失败',
}
const KIND_BADGE: Record<string, string> = {
  stage: '阶段',
  input: '输入',
  step_start: '开始',
  step_done: '完成',
  step_error: '报错',
  repair: 'AI 修复',
  ai: 'AI',
  privacy: '脱敏',
  validation: '校验',
  recipe_saved: '流程更新',
  activity: '提示',
  error: '错误',
  run_done: '结束',
}

function stepLiveDuration(step: LiveStepItem): string {
  if (step.duration_ms !== undefined && step.status !== 'running' && step.status !== 'repairing') {
    return duration(step.duration_ms) || '<1ms'
  }
  if (activeStepProgress.value?.step_id === step.step_id && activeStepProgress.value.elapsed_ms !== undefined) {
    return formatClock(activeStepProgress.value.elapsed_ms)
  }
  if (step.status === 'running' && step.started_elapsed_ms !== undefined) {
    return formatClock(Math.max(0, elapsedTotalMs.value - step.started_elapsed_ms))
  }
  return ''
}

async function copyText(text: string, key: string) {
  try {
    await navigator.clipboard.writeText(text)
    copied.value = key
    setTimeout(() => { if (copied.value === key) copied.value = '' }, 1800)
  } catch {
    toast.error('复制失败')
  }
}

function copyDiagnostics() {
  const payload = {
    run_id: run.value?.run_id ?? props.runId,
    recipe_name: pageTitle.value,
    recipe_version: run.value?.recipe_version,
    status: run.value?.status,
    created_at: run.value?.created_at,
    finished_at: run.value?.finished_at,
    elapsed_ms: elapsedTotalMs.value,
    execution_meta: executionMeta.value,
    stage: liveStage.value || undefined,
    stage_message: liveStageMessage.value || undefined,
    stage_timings: { ...(run.value?.validation?.stage_timings ?? {}), ...liveTimings.value },
    active_step_progress: activeStepProgress.value,
    error: run.value?.error,
    summary: run.value?.summary,
    steps: displaySteps.value.map((s) => ({
      step_id: s.step_id, name: s.name, kind: s.kind, formula: s.formula, status: s.status,
      duration_ms: s.duration_ms, rows_out: s.rows_out, error: s.error, warnings: s.warnings,
      attempts: s.attempts?.length ?? s.repairs?.length ?? 0,
    })),
    timeline: allTimeline.value,
  }
  void copyText(JSON.stringify(payload, null, 2), 'diag')
  toast.success('已复制完整诊断信息')
}

async function rerunStep(step: StepReport, params: Record<string, unknown>) {
  if (rerunning.value || !run.value) return
  selectedStep.value = null
  rerunning.value = true
  let nextRunId = ''
  const handle = runApi.rerun(run.value.run_id, step.step_id, params, (e) => {
    if ((e.type === 'run_created' || e.type === 'recipe_run_start') && e.run_id && !nextRunId) {
      nextRunId = String(e.run_id)
      void router.push({ name: 'run-detail', params: { runId: nextRunId } })
    }
  })
  try {
    await handle.done
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    rerunning.value = false
  }
}

async function loadTablePage(offset: number, limit: number) {
  const page = await runApi.tablePage(props.runId, viewingTable.value!.name, offset, limit)
  return { columns: page.columns.map((c) => c.name), rows: page.rows, total: page.total }
}
</script>

<template>
  <div class="h-full overflow-y-auto">
    <MascotLoader v-if="loading && !run" size="lg" class="h-full" />

    <div v-else-if="loadError && !run" class="mx-auto max-w-2xl px-6 py-20 text-center">
      <p class="text-sm text-error">{{ loadError }}</p>
      <div class="mt-4 flex justify-center gap-2">
        <RouterLink :to="backTo" class="btn-line">返回</RouterLink>
        <button type="button" class="btn-ink" @click="load()">重试</button>
      </div>
    </div>

    <div v-else-if="run" class="mx-auto w-full max-w-5xl px-6 pb-20 pt-6">
      <!-- 顶部导航 -->
      <nav class="flex min-w-0 items-center gap-3 text-xs text-mute" aria-label="返回">
        <RouterLink
          :to="backTo"
          class="btn-ink size-8 shrink-0 p-0 focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ink"
          title="返回运行记录"
          aria-label="返回运行记录"
        >
          <ArrowLeft class="size-3.5" aria-hidden="true" />
        </RouterLink>
        <RouterLink :to="backTo" class="truncate hover:text-ink hover:underline underline-offset-4">{{ backLabel }}</RouterLink>
        <span class="text-faint">/</span>
        <span class="shrink-0 text-ink">执行详情</span>
      </nav>

      <!-- 页面标题与操作 -->
      <header class="mt-5 flex flex-wrap items-start justify-between gap-4">
        <div class="flex min-w-0 flex-1 items-start gap-3">
          <RunStatusMascot :status="isRunning ? 'running' : run.status" :size="44" class="mt-0.5 shrink-0" />
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <h1 class="min-w-0 break-words text-xl font-semibold leading-snug tracking-tight text-ink sm:text-2xl">{{ pageTitle }}</h1>
              <span v-if="run.recipe_version" class="rounded-md bg-ink px-1.5 py-0.5 text-[11px] font-semibold text-white">v{{ run.recipe_version }}</span>
              <StatusPill :status="isRunning ? 'running' : run.status" :label="isRunning ? '运行中' : run.status_label" tag />
            </div>
            <div class="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-mute">
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md bg-paper px-2 py-0.5 font-mono text-[11px] text-ink transition hover:bg-line/50"
                title="点击复制运行 ID"
                @click="copyText(run.run_id, 'id')"
              >
                <span>{{ run.run_id }}</span>
                <Check v-if="copied === 'id'" class="size-3 text-success" />
                <Copy v-else class="size-3 text-faint" />
              </button>
              <span class="tabular-nums">开始于 {{ startedAtText }}</span>
              <span v-if="streamConnected" class="inline-flex items-center gap-1 text-info">
                <span class="size-1.5 animate-pulse rounded-full bg-info" />实时流已连接
              </span>
            </div>
          </div>
        </div>

        <div class="flex shrink-0 flex-wrap items-center gap-2">
          <button
            v-if="isRunning"
            type="button"
            class="btn-line h-9 gap-1.5 border-error/30 px-3.5 text-xs text-error hover:bg-error/5"
            :disabled="stopping"
            @click="stopExecution"
          >
            <LoaderCircle v-if="stopping" class="size-3.5 animate-spin" />
            <Square v-else class="size-3.5 fill-current" />
            {{ stopping ? '停止中…' : '停止执行' }}
          </button>
          <button type="button" class="btn-line h-9 gap-1.5 px-3 text-xs" @click="copyDiagnostics">
            <Check v-if="copied === 'diag'" class="size-3.5 text-success" />
            <Copy v-else class="size-3.5" />
            复制诊断信息
          </button>
          <button type="button" class="btn-line size-9 justify-center p-0" title="刷新状态" aria-label="刷新状态" @click="load(true)">
            <RefreshCw class="size-4" />
          </button>
          <button
            v-if="!isRunning"
            type="button"
            class="btn-line size-9 justify-center border-error/25 p-0 text-error hover:bg-error/5"
            title="删除这条运行记录"
            aria-label="删除这条运行记录"
            @click="removeExecution"
          >
            <Trash2 class="size-4" />
          </button>
        </div>
      </header>

      <!-- 顶部状态与实时诊断卡 -->
      <section class="mt-6 rounded-2xl border p-4 sm:p-5" :class="`banner-${bannerTone}`" role="status">
        <div class="flex flex-wrap items-center gap-3">
          <span class="status-circle" :class="`is-${bannerTone}`" aria-hidden="true">
            <LoaderCircle v-if="bannerTone === 'running'" class="size-4.5 animate-spin" />
            <Check v-else-if="bannerTone === 'success'" class="size-4.5 stroke-[2.4]" />
            <TriangleAlert v-else-if="bannerTone === 'warning'" class="size-4" />
            <X v-else class="size-4.5 stroke-[2.4]" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded-full bg-white/90 px-2.5 py-0.5 text-[11px] font-semibold text-ink shadow-2xs ring-1 ring-black/5">
                {{ currentStageLabel }}
              </span>
              <span class="text-[15px] font-semibold leading-snug text-ink">{{ bannerTitle }}</span>
            </div>
            <p v-if="isRunning" class="mt-1 text-xs text-mute">
              实时跟踪后端执行进度；如耗时异常，可直接在下方查看当前卡住的阶段、脚本输出与是否触发了 AI 或脱敏模型。
            </p>
          </div>
          <div class="shrink-0 text-right">
            <div class="font-mono text-lg font-semibold tabular-nums text-ink">
              {{ isRunning ? formatClock(elapsedTotalMs) : (duration(elapsedTotalMs) || '<1ms') }}
            </div>
            <div class="text-[11px] text-mute">{{ isRunning ? '已运行时间' : '总耗时' }}</div>
          </div>
        </div>

        <!-- 实时进度条 -->
        <div v-if="isRunning" class="mt-3.5 h-1.5 overflow-hidden rounded-full bg-black/[0.07]">
          <div class="h-full rounded-full bg-ink transition-all duration-300" :style="{ width: `${progressPercent}%` }" />
        </div>

        <!-- 4 项关键诊断指标 -->
        <dl class="mt-4 grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
          <div class="kpi-card">
            <dt class="flex items-center gap-1.5"><Cpu class="size-3.5 text-faint" />执行方式</dt>
            <dd class="mt-1 flex items-center gap-1.5">
              <span class="kpi-dot" :class="`is-${executionModeInfo.tone}`" />
              <span class="truncate">{{ executionModeInfo.label }}</span>
            </dd>
            <p class="mt-0.5 truncate text-[11px] text-mute" :title="executionModeInfo.sub">{{ executionModeInfo.sub }}</p>
          </div>
          <div class="kpi-card">
            <dt class="flex items-center gap-1.5"><Activity class="size-3.5 text-faint" />处理节点</dt>
            <dd class="mt-1 tabular-nums">
              {{ finishedStepCount }} / {{ displaySteps.length || (executionMeta.total_steps ?? 0) || '-' }}
            </dd>
            <p class="mt-0.5 truncate text-[11px] text-mute">
              <template v-if="displaySteps.some((s) => s.status === 'failed')">存在失败节点</template>
              <template v-else-if="displaySteps.some((s) => s.status === 'repairing')">正在自动修复中</template>
              <template v-else-if="isRunning">按录制顺序逐步执行</template>
              <template v-else>全部节点已结束</template>
            </p>
          </div>
          <div class="kpi-card">
            <dt class="flex items-center gap-1.5"><Clock class="size-3.5 text-faint" />耗时分布</dt>
            <dd class="mt-1 tabular-nums">
              {{ stageTimingItems.length ? `${stageTimingItems.length} 个阶段已记录` : (isRunning ? '统计中…' : (duration(elapsedTotalMs) || '<1ms')) }}
            </dd>
            <p class="mt-0.5 truncate text-[11px] text-mute">
              <template v-if="stageTimingItems.length">
                最长：{{ [...stageTimingItems].sort((a, b) => b.ms - a.ms)[0]!.label }} {{ duration([...stageTimingItems].sort((a, b) => b.ms - a.ms)[0]!.ms) }}
              </template>
              <template v-else>完成后展示各阶段耗时占比</template>
            </p>
          </div>
          <div class="kpi-card">
            <dt class="flex items-center gap-1.5"><HardDrive class="size-3.5 text-faint" />{{ activeStepProgress ? '实时沙箱状态' : '输入与输出' }}</dt>
            <dd class="mt-1 tabular-nums">
              <template v-if="activeStepProgress">
                <span v-if="activeStepProgress.output_file_count">已生成 {{ activeStepProgress.output_file_count }} 文件</span>
                <span v-else-if="activeStepProgress.done && activeStepProgress.total">校验 {{ activeStepProgress.done }}/{{ activeStepProgress.total }}</span>
                <span v-else>运行中 {{ formatClock(activeStepProgress.elapsed_ms ?? 0) }}</span>
              </template>
              <template v-else>
                输入 {{ inputInfos.length }} · 输出 {{ outputFiles.length }}
              </template>
            </dd>
            <p class="mt-0.5 truncate text-[11px] text-mute">
              <template v-if="activeStepProgress?.rss_mb">脚本进程内存约 {{ activeStepProgress.rss_mb }} MB</template>
              <template v-else-if="activeStepProgress?.filename">{{ activeStepProgress.filename }}</template>
              <template v-else-if="tables.length">保留 {{ tables.length }} 张中间表可查看</template>
              <template v-else>{{ isRunning ? '脚本执行中…' : '可点击下方查看文件' }}</template>
            </p>
          </div>
        </dl>

        <!-- 阶段耗时条 -->
        <div v-if="stageTimingItems.length" class="mt-3.5 rounded-xl bg-white/85 px-3.5 py-2.5 ring-1 ring-black/5">
          <div class="flex h-2 overflow-hidden rounded-full bg-paper">
            <div
              v-for="item in stageTimingItems"
              :key="item.key"
              :style="{ width: `${item.pct}%`, background: item.color }"
              :title="`${item.label}：${duration(item.ms)}`"
            />
          </div>
          <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-mute">
            <span v-for="item in stageTimingItems" :key="item.key" class="inline-flex items-center gap-1.5 tabular-nums">
              <span class="size-2 rounded-full" :style="{ background: item.color }" />
              <span>{{ item.label }}</span>
              <strong class="font-medium text-ink">{{ duration(item.ms) || `${item.ms}ms` }}</strong>
            </span>
          </div>
        </div>

        <!-- 正在运行的 Python 脚本实时终端输出 -->
        <div v-if="activeStepProgress && (activeStepProgress.stdout_tail || activeStepProgress.stderr_tail)" class="mt-3.5 overflow-hidden rounded-xl border border-line bg-[#111319] text-[#dbe6f6]">
          <div class="flex items-center justify-between border-b border-white/10 px-3.5 py-2 text-[11px] text-white/70">
            <span class="inline-flex items-center gap-1.5 font-medium text-white">
              <Terminal class="size-3.5" />第 {{ activeStepProgress.step_id }} 步实时脚本输出
            </span>
            <span class="font-mono tabular-nums">
              {{ formatClock(activeStepProgress.elapsed_ms ?? 0) }}
              <template v-if="activeStepProgress.output_file_count"> · {{ activeStepProgress.output_file_count }} 文件</template>
              <template v-if="activeStepProgress.rss_mb"> · {{ activeStepProgress.rss_mb }} MB</template>
            </span>
          </div>
          <pre v-if="activeStepProgress.stdout_tail" class="max-h-44 overflow-auto whitespace-pre-wrap px-3.5 py-2.5 font-mono text-[11.5px] leading-relaxed">{{ activeStepProgress.stdout_tail }}</pre>
          <pre v-if="activeStepProgress.stderr_tail" class="max-h-36 overflow-auto whitespace-pre-wrap border-t border-white/10 bg-[#2a1317] px-3.5 py-2.5 font-mono text-[11.5px] leading-relaxed text-[#ffb4b4]">{{ activeStepProgress.stderr_tail }}</pre>
        </div>

        <!-- 报错与异常提示 -->
        <div
          v-if="run.error || run.summary"
          class="mt-3.5 whitespace-pre-wrap rounded-xl border border-error/20 bg-white/95 px-3.5 py-2.5 text-[13px] leading-6 text-error"
          role="alert"
        >{{ run.summary || run.error }}</div>
        <ul
          v-if="failedChecks.length"
          class="mt-2.5 space-y-1 rounded-xl border border-[#f2d6a2] bg-white/90 px-3.5 py-2.5 text-xs leading-5 text-[#8a5a00]"
        >
          <li v-for="check in failedChecks" :key="check.rule_id" class="flex items-start gap-1.5">
            <TriangleAlert class="mt-0.5 size-3.5 shrink-0" /><span>{{ check.message || check.description }}</span>
          </li>
        </ul>
      </section>

      <!-- 主内容标签 -->
      <div class="mt-7 inline-flex rounded-full bg-paper/90 p-1.5" role="tablist" aria-label="执行详情分类">
        <button
          v-for="item in TABS"
          :key="item.key"
          type="button"
          role="tab"
          :aria-selected="tab === item.key"
          class="rounded-full px-4 py-1.5 text-sm transition"
          :class="tab === item.key ? 'bg-white font-medium text-ink shadow-[0_2px_8px_rgba(34,34,66,0.08)]' : 'text-mute hover:bg-white/60 hover:text-ink'"
          @click="setTab(item.key)"
        >
          {{ item.label }}
          <span v-if="item.key === 'steps' && displaySteps.length" class="ml-1 text-xs tabular-nums text-faint">{{ displaySteps.length }}</span>
          <span v-else-if="item.key === 'logs' && allTimeline.length" class="ml-1 text-xs tabular-nums text-faint">{{ allTimeline.length }}</span>
          <span v-else-if="item.key === 'files' && outputFiles.length" class="ml-1 text-xs tabular-nums text-faint">{{ outputFiles.length }}</span>
        </button>
      </div>

      <!-- 1. 处理节点 -->
      <section v-if="tab === 'steps'" class="mt-6 space-y-4">
        <ol v-if="displaySteps.length" class="rounded-2xl border border-line bg-white p-2">
          <li v-for="step in displaySteps" :key="step.step_id" class="step-item">
            <div class="flex items-center gap-3 rounded-xl px-3 py-2.5 transition" :class="step.report ? 'cursor-pointer hover:bg-paper' : ''" @click="step.report && (selectedStep = step.report)">
              <span class="step-no" :class="`is-${step.status}`">
                <LoaderCircle v-if="step.status === 'running' || step.status === 'repairing'" class="size-3.5 animate-spin" />
                <Check v-else-if="step.status === 'success' || step.status === 'repaired'" class="size-3.5" />
                <TriangleAlert v-else-if="step.status === 'warning'" class="size-3.5" />
                <X v-else-if="step.status === 'failed'" class="size-3.5" />
                <template v-else>{{ step.step_id }}</template>
              </span>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="truncate text-sm font-semibold text-ink">{{ step.name }}</span>
                  <span v-if="step.formula || step.kind" class="rounded-md bg-paper px-1.5 py-0.5 text-[11px] font-medium text-mute">
                    {{ recipeToolLabel({ kind: step.kind, formula: step.formula, formula_kind: step.formula_kind }) }}
                  </span>
                </div>
                <p v-if="step.description" class="mt-0.5 truncate text-xs text-mute">{{ step.description }}</p>
              </div>
              <div class="flex shrink-0 items-center gap-3 text-xs tabular-nums">
                <span v-if="step.rows_out !== undefined && step.status !== 'pending'" class="hidden text-mute sm:inline">{{ step.rows_out.toLocaleString() }} 行</span>
                <span v-if="stepLiveDuration(step)" class="font-mono text-mute">{{ stepLiveDuration(step) }}</span>
                <span class="step-status" :class="`is-${step.status}`">{{ STEP_STATUS_TEXT[step.status] ?? step.status }}</span>
                <ChevronRight v-if="step.report" class="size-4 text-faint" />
              </div>
            </div>

            <!-- 节点内联错误 / 修复记录 / 警告 -->
            <div v-if="step.error || step.warnings?.length || step.attempts?.length || step.repairs?.length" class="mb-2 ml-11 mr-3 space-y-1.5">
              <div v-if="step.error" class="flex items-start gap-1.5 rounded-lg bg-error/5 px-3 py-2 text-xs leading-5 text-error">
                <CircleX class="mt-0.5 size-3.5 shrink-0" /><span class="whitespace-pre-wrap">{{ step.error }}</span>
              </div>
              <div v-for="(w, i) in step.warnings ?? []" :key="`w${i}`" class="flex items-start gap-1.5 rounded-lg bg-[#fffaf0] px-3 py-1.5 text-xs leading-5 text-[#8a5a00]">
                <TriangleAlert class="mt-0.5 size-3.5 shrink-0" /><span>{{ w }}</span>
              </div>
              <div v-if="step.attempts?.length || step.repairs?.length" class="rounded-lg border border-line/80 bg-paper/60 px-3 py-2 text-xs">
                <div class="mb-1 flex items-center gap-1.5 font-medium text-[#6265dc]">
                  <Wrench class="size-3.5" />AI 自动修复记录（{{ step.attempts?.length || step.repairs?.length }} 次）
                </div>
                <ul class="space-y-1 text-mute">
                  <template v-if="step.attempts?.length">
                    <li v-for="(a, i) in step.attempts" :key="`a${i}`">
                      <span class="text-error">第 {{ a.attempt }} 次报错：{{ a.error }}</span>
                      <span v-if="a.explanation" class="block text-ink/80">{{ a.explanation }}</span>
                    </li>
                  </template>
                  <template v-else>
                    <li v-for="(r, i) in step.repairs" :key="`r${i}`">
                      第 {{ r.attempt }} 次：{{ r.status === 'gave_up' ? '放弃修复' : r.status === 'retry' ? (r.explanation || '重新执行') : '调用模型修复中…' }}
                    </li>
                  </template>
                </ul>
              </div>
            </div>
          </li>
        </ol>
        <p v-else class="rounded-2xl border border-dashed border-line py-12 text-center text-sm text-faint">
          {{ isRunning ? '正在等待节点启动…' : '本次运行没有记录步骤明细' }}
        </p>

        <!-- 中间工作区表（结束后可直接翻页查看） -->
        <section v-if="tables.length" class="pt-2">
          <h2 class="sec-title">中间数据表<small>{{ tables.length }}</small></h2>
          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
            <button
              v-for="t in tables"
              :key="t.name"
              type="button"
              class="flex items-center gap-2.5 rounded-xl border border-line bg-white px-3.5 py-2.5 text-left transition hover:border-ink/25 hover:bg-paper/40"
              @click="viewingTable = { name: t.name, label: t.label || t.name }"
            >
              <Table2 class="size-4 shrink-0 text-mute" />
              <div class="min-w-0 flex-1">
                <div class="truncate font-mono text-xs font-semibold text-ink">{{ t.name }}</div>
                <div class="truncate text-[11px] text-faint">{{ t.rows.toLocaleString() }} 行 × {{ t.cols }} 列</div>
              </div>
              <Eye class="size-3.5 shrink-0 text-faint" />
            </button>
          </div>
        </section>
      </section>

      <!-- 2. 运行日志与时间线 -->
      <section v-else-if="tab === 'logs'" class="mt-6 space-y-5">
        <div class="flex flex-wrap items-center gap-2">
          <div class="flex flex-wrap gap-1">
            <button
              v-for="f in ([
                { key: 'all', label: '全部' },
                { key: 'stages', label: '关键阶段' },
                { key: 'steps', label: '处理节点' },
                { key: 'ai', label: 'AI 与脱敏' },
                { key: 'errors', label: '错误与警告' },
              ] as const)"
              :key="f.key"
              type="button"
              class="rounded-lg px-3 py-1.5 text-xs transition"
              :class="logFilter === f.key ? 'bg-ink font-medium text-white' : 'bg-paper text-mute hover:text-ink'"
              @click="logFilter = f.key"
            >
              {{ f.label }}
            </button>
          </div>
          <label class="ml-auto flex min-w-48 items-center gap-2 rounded-xl border border-line bg-white px-3 py-1.5 focus-within:border-ink/35">
            <Search class="size-3.5 shrink-0 text-faint" />
            <input v-model="logQuery" type="search" class="min-w-0 flex-1 bg-transparent text-xs outline-none" placeholder="搜索日志或报错…" />
          </label>
          <label v-if="isRunning" class="inline-flex cursor-pointer items-center gap-1.5 text-xs text-mute">
            <input v-model="autoScrollLogs" type="checkbox" class="checkbox checkbox-xs" />自动滚动
          </label>
        </div>

        <div ref="logBoxRef" class="max-h-[540px] overflow-y-auto rounded-2xl border border-line bg-white p-2">
          <ol v-if="filteredTimeline.length" class="divide-y divide-[#f2f1ee]">
            <li v-for="(entry, idx) in filteredTimeline" :key="idx" class="px-2.5 py-2">
              <div class="flex items-start gap-2.5 text-xs">
                <span class="w-16 shrink-0 pt-0.5 font-mono text-[11px] tabular-nums text-faint">
                  {{ entry.ts.slice(11, 19) }}
                </span>
                <span class="w-14 shrink-0 pt-0.5 font-mono text-[11px] tabular-nums text-mute">
                  +{{ (entry.elapsed_ms / 1000).toFixed(1) }}s
                </span>
                <span
                  class="shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium"
                  :class="entry.level === 'error' ? 'bg-error/10 text-error' : entry.level === 'warning' ? 'bg-warning/15 text-[#8a5a00]' : 'bg-paper text-mute'"
                >
                  {{ KIND_BADGE[entry.kind] || entry.kind }}
                </span>
                <div class="min-w-0 flex-1">
                  <p class="break-words leading-5" :class="entry.level === 'error' ? 'font-medium text-error' : 'text-ink'">
                    {{ entry.title }}
                  </p>
                  <pre
                    v-if="entry.detail && expandedLogs[idx]"
                    class="mt-1.5 max-h-64 overflow-auto rounded-lg bg-[#151923] p-2.5 font-mono text-[11px] leading-relaxed text-[#dbe6f6]"
                  >{{ JSON.stringify(entry.detail, null, 2) }}</pre>
                </div>
                <button
                  v-if="entry.detail"
                  type="button"
                  class="icon-btn size-6 shrink-0"
                  :aria-expanded="!!expandedLogs[idx]"
                  title="展开明细"
                  @click="expandedLogs[idx] = !expandedLogs[idx]"
                >
                  <ChevronDown class="size-3.5 transition" :class="expandedLogs[idx] ? 'rotate-180' : ''" />
                </button>
              </div>
            </li>
          </ol>
          <p v-else class="py-12 text-center text-sm text-faint">
            {{ allTimeline.length ? '没有匹配的日志条目' : '本次运行未记录详细事件时间线（旧运行记录仅保留步骤摘要）' }}
          </p>
        </div>

        <!-- 脚本 stdout / stderr 汇总 -->
        <section v-if="stepLogsList.length" class="space-y-3">
          <h2 class="sec-title">脚本控制台输出<small>{{ stepLogsList.length }}</small></h2>
          <div v-for="item in stepLogsList" :key="item.step_id" class="overflow-hidden rounded-2xl border border-line bg-[#111319] text-[#dbe6f6]">
            <div class="flex items-center justify-between border-b border-white/10 px-4 py-2 text-xs">
              <span class="font-medium text-white">第 {{ item.step_id }} 步 · {{ item.name }}</span>
              <button
                type="button"
                class="text-[11px] text-white/70 hover:text-white"
                @click="copyText([item.stdout, item.stderr].filter(Boolean).join('\n--- stderr ---\n'), `log-${item.step_id}`)"
              >
                {{ copied === `log-${item.step_id}` ? '已复制' : '复制输出' }}
              </button>
            </div>
            <pre v-if="item.stdout" class="max-h-72 overflow-auto whitespace-pre-wrap p-3.5 font-mono text-[11.5px] leading-relaxed">{{ item.stdout }}</pre>
            <pre v-if="item.stderr" class="max-h-60 overflow-auto whitespace-pre-wrap border-t border-white/10 bg-[#2a1317] p-3.5 font-mono text-[11.5px] leading-relaxed text-[#ffb4b4]">{{ item.stderr }}</pre>
          </div>
        </section>
      </section>

      <!-- 3. 输入输出与校验 -->
      <section v-else class="mt-6 space-y-6">
        <!-- 输出文件 -->
        <div>
          <div class="mb-2 flex items-center justify-between gap-2">
            <h2 class="sec-title !mb-0">输出文件<small v-if="outputFiles.length">{{ outputFiles.length }}</small></h2>
            <button
              v-if="outputFiles.length >= 2 && outputFiles.length <= OUTPUT_FOLDER_THRESHOLD"
              type="button"
              class="btn-ink h-7 gap-1.5 px-3 py-0 text-xs"
              :disabled="downloadingZip"
              @click="downloadAllOutputs"
            >
              <LoaderCircle v-if="downloadingZip" class="size-3.5 animate-spin" /><Download v-else class="size-3.5" />打包下载全部 (.zip)
            </button>
          </div>
          <OutputFolderCard
            v-if="outputFiles.length > OUTPUT_FOLDER_THRESHOLD"
            :name="outputFolderName"
            :files="outputFolderItems"
            variant="card"
            @preview="(file) => openFilePreview(file.file_id)"
          />
          <ul v-else-if="outputFiles.length" class="card-list">
            <li v-for="file in outputFiles" :key="file.id" class="flex items-center gap-3">
              <FileArchive v-if="isArchiveFile(file)" class="size-4 shrink-0 text-[#1a9c5b]" />
              <FileSpreadsheet v-else class="size-4 shrink-0 text-[#1a9c5b]" />
              <button type="button" class="min-w-0 flex-1 truncate text-left text-sm font-semibold text-ink hover:underline" @click="openFilePreview(file.id)">{{ file.name }}</button>
              <button v-if="!isArchiveFile(file)" type="button" class="btn-line h-7 gap-1 px-2.5 py-0 text-xs" @click="openFilePreview(file.id)"><Eye class="size-3.5" />查看</button>
              <a :href="fileApi.downloadUrl(file.id)" class="btn-ink h-7 gap-1 px-3 py-0 text-xs"><Download class="size-3.5" />下载</a>
            </li>
          </ul>
          <p v-else class="rounded-2xl border border-dashed border-line py-8 text-center text-xs text-faint">
            {{ isRunning ? '运行完成后在这里展示输出文件' : '本次执行未生成结果文件' }}
          </p>
        </div>

        <!-- 输入文件 -->
        <div v-if="inputInfos.length">
          <h2 class="sec-title">输入文件<small>{{ inputInfos.length }}</small></h2>
          <ul class="card-list">
            <li v-for="(item, idx) in inputInfos" :key="`${item.alias}-${idx}`" class="space-y-1">
              <div class="flex items-center gap-2.5">
                <Sheet class="size-4 shrink-0 text-mute" />
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-2">
                    <button v-if="item.fileId" type="button" class="truncate text-sm font-medium text-ink hover:underline" @click="openFilePreview(item.fileId)">{{ item.filename }}</button>
                    <span v-else class="truncate text-sm font-medium text-ink">{{ item.filename }}</span>
                    <span v-if="item.sheet" class="rounded bg-paper px-1.5 py-0.5 text-[11px] text-mute">{{ item.sheet }}</span>
                  </div>
                  <div v-if="item.rows !== undefined || Object.keys(item.renames).length" class="mt-0.5 text-xs text-faint">
                    <span v-if="item.rows !== undefined">{{ item.rows.toLocaleString() }} 行<template v-if="item.cols"> × {{ item.cols }} 列</template></span>
                    <span v-if="Object.keys(item.renames).length" class="ml-2">
                      列名映射：{{ Object.entries(item.renames).map(([k, v]) => `${k}→${v}`).join('、') }}
                    </span>
                  </div>
                </div>
                <span v-if="item.fileId" class="flex shrink-0 items-center">
                  <button type="button" class="icon-btn size-7" title="查看" @click="openFilePreview(item.fileId)"><Eye class="size-3.5" /></button>
                  <a :href="fileApi.downloadUrl(item.fileId)" class="icon-btn size-7" title="下载"><Download class="size-3.5" /></a>
                </span>
              </div>
              <p v-for="(w, wi) in item.warnings" :key="wi" class="pl-6 text-xs text-[#8a5a00]">{{ w }}</p>
            </li>
          </ul>
        </div>

        <!-- 全部校验规则 -->
        <div v-if="checks.length">
          <h2 class="sec-title">结果校验<small>{{ checks.length }}</small></h2>
          <ul class="card-list">
            <li v-for="(check, idx) in checks" :key="`${check.rule_id}-${idx}`" class="flex items-start gap-2.5 text-xs">
              <CircleCheck v-if="check.status === 'pass'" class="mt-0.5 size-4 shrink-0 text-success" />
              <TriangleAlert v-else-if="check.status === 'warn'" class="mt-0.5 size-4 shrink-0 text-[#b7770c]" />
              <CircleAlert v-else class="mt-0.5 size-4 shrink-0 text-error" />
              <div class="min-w-0 flex-1">
                <div class="font-medium text-ink">{{ check.description || check.rule_id }}</div>
                <p v-if="check.message" class="mt-0.5 text-mute">{{ check.message }}</p>
              </div>
              <span class="shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium" :class="check.status === 'pass' ? 'bg-success/10 text-success' : check.status === 'warn' ? 'bg-warning/15 text-[#8a5a00]' : 'bg-error/10 text-error'">
                {{ check.status === 'pass' ? '通过' : check.status === 'warn' ? '提示' : '未通过' }}
              </span>
            </li>
          </ul>
        </div>
      </section>
    </div>

    <StepDetail
      v-if="selectedStep"
      :step-id="selectedStep.step_id"
      :name="selectedStep.name"
      :formula-name="selectedStep.formula_name"
      :formula="selectedStep.formula"
      :kind="selectedStep.kind"
      :formula-kind="selectedStep.formula_kind"
      :description="selectedStep.description"
      :status="selectedStep.status"
      :report="selectedStep"
      :params="selectedStep.params"
      :run-id="run?.run_id ?? runId"
      :error="selectedStep.error"
      :can-rerun="!!run?.recipe_id && !isRunning && !rerunning"
      @close="selectedStep = null"
      @rerun="(params) => rerunStep(selectedStep!, params)"
    />

    <TableViewer
      v-if="viewingTable"
      :title="viewingTable.label"
      :subtitle="`中间表 · ${viewingTable.name}`"
      :loader="loadTablePage"
      @close="viewingTable = null"
    />
  </div>
</template>

<style scoped>
.banner-running { border-color: var(--color-line); background: var(--color-paper); }
.banner-success { border-color: #cdecd9; background: #f3fbf6; }
.banner-warning { border-color: #f3ddb2; background: #fffaf0; }
.banner-error { border-color: #f7cfcf; background: #fef5f5; }

.status-circle {
  display: inline-flex;
  width: 38px;
  height: 38px;
  flex: none;
  align-items: center;
  justify-content: center;
  border-radius: 9999px;
}
.status-circle.is-running { border: 1px solid var(--color-line); background: #fff; color: var(--color-ink); }
.status-circle.is-success { background: #22b573; color: #fff; }
.status-circle.is-warning { background: #f2a21b; color: #fff; }
.status-circle.is-error { background: var(--color-error); color: #fff; }

.kpi-card {
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.9);
  padding: 10px 12px;
  box-shadow: inset 0 0 0 1px rgba(20, 20, 28, 0.06);
}
.kpi-card dt { color: var(--color-mute); font-size: 11.5px; }
.kpi-card dd { color: var(--color-ink); font-size: 14px; font-weight: 600; }

.kpi-dot { width: 8px; height: 8px; flex: none; border-radius: 9999px; }
.kpi-dot.is-success { background: #22b573; }
.kpi-dot.is-warn { background: #f2a21b; }
.kpi-dot.is-info { background: #6265dc; }

.sec-title {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin: 0 2px 10px;
  color: var(--color-ink);
  font-size: 14.5px;
  font-weight: 600;
}
.sec-title small { color: var(--color-faint); font-size: 12px; font-weight: 500; font-variant-numeric: tabular-nums; }

.card-list {
  margin: 0;
  border: 1px solid var(--color-line);
  border-radius: 16px;
  background: #fff;
  padding: 4px 16px;
  list-style: none;
}
.card-list > li { padding: 11px 0; }
.card-list > li + li { border-top: 1px solid #f2f1ee; }

.step-item + .step-item { border-top: 1px solid #f2f1ee; }
.step-no {
  display: inline-flex;
  width: 24px;
  height: 24px;
  flex: none;
  align-items: center;
  justify-content: center;
  border-radius: 9999px;
  background: var(--color-paper);
  color: var(--color-mute);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.step-no.is-running, .step-no.is-repairing { background: color-mix(in srgb, var(--color-info) 12%, transparent); color: var(--color-info); }
.step-no.is-success, .step-no.is-repaired { background: color-mix(in srgb, var(--color-success) 14%, transparent); color: var(--color-success); }
.step-no.is-warning { background: color-mix(in srgb, var(--color-warning) 18%, transparent); color: #8a5a00; }
.step-no.is-failed { background: color-mix(in srgb, var(--color-error) 12%, transparent); color: var(--color-error); }

.step-status { font-size: 12px; font-weight: 500; color: var(--color-faint); }
.step-status.is-running, .step-status.is-repairing { color: var(--color-info); }
.step-status.is-success, .step-status.is-repaired { color: var(--color-success); }
.step-status.is-warning { color: #8a5a00; }
.step-status.is-failed { color: var(--color-error); }
</style>
