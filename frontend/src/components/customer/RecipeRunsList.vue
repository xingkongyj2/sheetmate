<script setup lang="ts">
/**
 * 一个流程的运行记录（流程详情页「运行记录」标签）：按天分组——今天、昨天，再往前显示日期；
 * 每行展示专用小团子 IP 状态图标 + 第 N 次执行 + 执行状态 + 执行时间 + 结果查看/下载。
 */
import { ChevronRight, Download, Eye, Folder, LoaderCircle, Trash2 } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { fileApi, runApi } from '@/api'
import { errorText } from '@/api/http'
import type { RunBrief } from '@/api/types'
import MascotLoader from '@/components/brand/MascotLoader.vue'
import RunStatusMascot from '@/components/brand/RunStatusMascot.vue'
import StatusPill from '@/components/common/StatusPill.vue'
import { primaryRunDeliveryId, runDeliveryFiles } from '@/composables/deliveryFiles'
import { useConfirm } from '@/composables/useConfirm'
import { useFilePreview } from '@/composables/useFilePreview'
import { useToast } from '@/composables/useToast'

import RunDetailDialog from './RunDetailDialog.vue'

const props = defineProps<{ recipeId: string; recipeName: string; customerId?: string | null }>()
const emit = defineEmits<{ changed: [] }>()
const toast = useToast()
const { confirmDelete } = useConfirm()
const runs = ref<RunBrief[]>([])
const loading = ref(true)
const loadError = ref('')
const selectedRun = ref<{ id: string; sequence: number } | null>(null)
const zippingRunId = ref<string | null>(null)
const openFilePreview = useFilePreview()
let requestVersion = 0
let pollTimer: ReturnType<typeof setInterval> | undefined

async function downloadRunZip(run: Row) {
  if (zippingRunId.value || run.output_files.length < 2) return
  zippingRunId.value = run.run_id
  try {
    const base = (props.recipeName || '运行结果').replace(/[\\/:*?"<>|]+/g, '_')
    await fileApi.downloadZip(run.output_files.map((file) => file.id), `${base}_第${run.sequence}次_${run.output_files.length}个文件.zip`)
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    zippingRunId.value = null
  }
}

async function load(silent = false) {
  const version = ++requestVersion
  if (!silent) {
    loading.value = true
    loadError.value = ''
  }
  try {
    const records = await runApi.list({ recipe_id: props.recipeId, customer_id: props.customerId ?? undefined })
    if (version === requestVersion) runs.value = records
  } catch (error) {
    if (version === requestVersion && !silent) loadError.value = errorText(error)
  } finally {
    if (version === requestVersion && !silent) loading.value = false
  }
}

async function onChanged() {
  emit('changed')
  await load()
}

async function removeRun(run: Row) {
  if (run.status === 'running') {
    toast.info('该运行正在执行中，请先停止后再删除')
    return
  }
  const outputHint = run.output_files.length
    ? `本次执行产生的 ${run.output_files.length} 个输出文件和中间数据也会一起清理，客户原文件不受影响。`
    : '本次运行的记录和中间数据会被删除，客户原文件不受影响。'
  if (!await confirmDelete({
    title: '删除这条运行记录？',
    target: `${props.recipeName} · 第 ${run.sequence} 次执行`,
    description: `${outputHint}此操作无法撤销。`,
    confirmText: '删除记录',
    action: () => runApi.remove(run.run_id),
  })) return
  if (selectedRun.value?.id === run.run_id) selectedRun.value = null
  runs.value = runs.value.filter((item) => item.run_id !== run.run_id)
  toast.success('已删除运行记录')
  emit('changed')
}

// ---- 按天分组 ----
const pad = (n: number) => String(n).padStart(2, '0')
const dayKey = (date: Date) => `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
function dayLabel(date: Date): string {
  const today = new Date()
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1)
  if (dayKey(date) === dayKey(today)) return '今天'
  if (dayKey(date) === dayKey(yesterday)) return '昨天'
  const md = `${date.getMonth() + 1}月${date.getDate()}日`
  return date.getFullYear() === today.getFullYear() ? md : `${date.getFullYear()}年${md}`
}

type Row = RunBrief & { sequence: number; output_file_id: string | null; output_files: { id: string; name: string }[]; time: string }
const groups = computed(() => {
  const result: { key: string; label: string; runs: Row[] }[] = []
  const total = runs.value.length
  runs.value.forEach((run, index) => {
    const date = new Date(run.created_at)
    const key = Number.isNaN(date.getTime()) ? run.created_at.slice(0, 10) : dayKey(date)
    let group = result.find((item) => item.key === key)
    if (!group) {
      group = { key, label: Number.isNaN(date.getTime()) ? key : dayLabel(date), runs: [] }
      result.push(group)
    }
    group.runs.push({
      ...run,
      sequence: total - index,
      output_file_id: primaryRunDeliveryId(run),
      output_files: runDeliveryFiles(run),
      time: Number.isNaN(date.getTime()) ? run.created_at.slice(11, 16) : `${pad(date.getHours())}:${pad(date.getMinutes())}`,
    })
  })
  return result
})

onMounted(() => {
  void load()
  pollTimer = setInterval(() => {
    if (runs.value.some((r) => r.status === 'running')) void load(true)
  }, 5000)
})
onBeforeUnmount(() => {
  requestVersion++
  if (pollTimer !== undefined) clearInterval(pollTimer)
})
</script>

<template>
  <div>
    <MascotLoader v-if="loading" size="sm" class="h-36" />
    <div v-else-if="loadError" class="card-soft py-8 text-center" role="alert">
      <p class="text-sm text-error">{{ loadError }}</p>
      <button type="button" class="btn-line mt-3" @click="load()">重新加载</button>
    </div>
    <p v-else-if="!runs.length" class="card-soft py-10 text-center text-sm text-faint">还没有运行过</p>
    <div v-else class="space-y-8">
      <section v-for="group in groups" :key="group.key">
        <h2 class="run-day">{{ group.label }}<small>{{ group.runs.length }}</small></h2>
        <ul class="run-card">
          <li v-for="run in group.runs" :key="run.run_id" class="run-row">
            <!-- 整行可点：一个铺满整行的按钮打开详情；查看 / 下载按钮浮在它上面 -->
            <button
              type="button"
              class="run-hit"
              :aria-label="`查看 ${recipeName} 第 ${run.sequence} 次执行（${group.label} ${run.time}）的详情`"
              @click="selectedRun = { id: run.run_id, sequence: run.sequence }"
            />
            <RunStatusMascot :status="run.status" :size="36" class="pointer-events-none" />
            <div class="pointer-events-none flex min-w-0 flex-1 flex-wrap items-center gap-x-2.5 gap-y-1">
              <span class="text-[14.5px] font-semibold tabular-nums text-ink">第 {{ run.sequence }} 次执行</span>
              <time :datetime="run.created_at" class="text-[14.5px] font-semibold tabular-nums text-ink">{{ run.time }}</time>
              <StatusPill :status="run.status" :label="run.status_label" tag />
              <span v-if="run.recipe_version" class="tag">v{{ run.recipe_version }}</span>
            </div>
            <span v-if="run.output_files.length > 1" class="relative z-[1] flex shrink-0 items-center gap-1">
              <button
                type="button"
                class="inline-flex h-7 items-center gap-1 rounded-lg bg-[#fff5db] px-2 text-xs font-medium tabular-nums text-[#9a6000] transition hover:bg-[#ffebc0]"
                :title="`打开第 ${run.sequence} 次执行的输出文件夹（${run.output_files.length} 个文件）`"
                @click="selectedRun = { id: run.run_id, sequence: run.sequence }"
              >
                <Folder class="size-3.5" aria-hidden="true" />{{ run.output_files.length }} 个文件
              </button>
              <button
                type="button"
                class="icon-btn"
                :disabled="zippingRunId === run.run_id"
                :title="`打包下载全部 ${run.output_files.length} 个结果文件 (.zip)`"
                :aria-label="`打包下载第 ${run.sequence} 次执行的全部 ${run.output_files.length} 个结果文件`"
                @click="downloadRunZip(run)"
              >
                <LoaderCircle v-if="zippingRunId === run.run_id" class="size-4 animate-spin" /><Download v-else class="size-4" />
              </button>
            </span>
            <span v-else-if="run.output_file_id" class="relative z-[1] flex shrink-0 items-center gap-0.5">
              <button type="button" class="icon-btn" title="查看结果" aria-label="查看结果" @click="openFilePreview(run.output_file_id)"><Eye class="size-4" /></button>
              <a :href="fileApi.downloadUrl(run.output_file_id)" class="icon-btn" title="下载结果" aria-label="下载结果"><Download class="size-4" /></a>
            </span>
            <button
              type="button"
              class="icon-btn relative z-[1] shrink-0 hover:text-error"
              :disabled="run.status === 'running'"
              :title="run.status === 'running' ? '运行中，请先停止后再删除' : '删除这条运行记录'"
              :aria-label="`删除第 ${run.sequence} 次执行记录`"
              @click.stop="removeRun(run)"
            >
              <Trash2 class="size-4" />
            </button>
            <ChevronRight class="pointer-events-none size-4 shrink-0 text-faint" />
          </li>
        </ul>
      </section>
    </div>
    <RunDetailDialog
      v-if="selectedRun"
      :run-id="selectedRun.id"
      :sequence="selectedRun.sequence"
      @close="selectedRun = null"
      @changed="onChanged"
    />
  </div>
</template>

<style scoped>
.run-day { display: flex; align-items: baseline; gap: 8px; margin: 0 2px 10px; color: var(--color-ink); font-size: 16px; font-weight: 700; line-height: 1.35; }
.run-day small { color: var(--color-faint); font-size: 12.5px; font-weight: 500; font-variant-numeric: tabular-nums; }
.run-card { margin: 0; border: 1px solid var(--color-line); border-radius: 16px; background: #fff; padding: 6px; list-style: none; }
.run-row { position: relative; display: flex; align-items: center; gap: 12px; border-radius: 12px; padding: 10px 12px; transition: background-color .15s; }
.run-row:hover { background: var(--color-paper); }
.run-row + .run-row::before { content: ''; position: absolute; top: 0; left: 12px; right: 12px; border-top: 1px solid #f2f1ee; }
.run-row:hover::before, .run-row:hover + .run-row::before { border-color: transparent; }
.run-hit { position: absolute; inset: 0; border-radius: 12px; }
.run-hit:focus-visible { outline: 2px solid var(--color-ink); outline-offset: 2px; }
.run-row .icon-btn:hover { background: #fff; }
</style>
