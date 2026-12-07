<script setup lang="ts">
/**
 * Excel 预览工具导航栏：
 * - 查找搜索（支持 Ctrl/Cmd+F、上下跳转、区分大小写、整格匹配、仅看匹配行）
 * - 列筛选（支持按值多选与文本/数值/空值条件过滤、多列组合、自动/手动表头行）
 * - 视图工具（冻结表头、网格线切换、回到顶部 A1、多格选区求和/均值汇总）
 */
import {
  ArrowUpToLine,
  Check,
  ChevronDown,
  ChevronUp,
  Filter,
  Grid3x3,
  ListFilter,
  PanelTop,
  Plus,
  RotateCcw,
  Search,
  X,
} from '@lucide/vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import {
  FILTER_OPERATOR_LABELS,
  formatFilterChip,
  getColumnValueSummary,
  isConditionEffective,
  type ColumnFilter,
  type ColumnOption,
  type FilterOperator,
  type SearchMatch,
  type SelectionSummary,
  type SheetIndex,
} from './sheetTools'

const props = withDefaults(defineProps<{
  index: SheetIndex | null
  columns: ColumnOption[]
  headerRow: number
  filters: ColumnFilter[]
  searchQuery: string
  caseSensitive: boolean
  exactMatch: boolean
  filterSearchRows: boolean
  matches: SearchMatch[]
  matchesTruncated?: boolean
  activeMatchIndex: number
  totalDataRows: number
  visibleDataRows: number
  hasActiveFilter: boolean
  preferredColumn?: number | null
  /** 仅 Univer 表格预览模式开启视图工具（冻结表头、网格线、回到 A1） */
  viewTools?: boolean
  frozenRows?: number
  showGridlines?: boolean
  selectionSummary?: SelectionSummary | null
  disabled?: boolean
}>(), {
  matchesTruncated: false,
  preferredColumn: null,
  viewTools: true,
  frozenRows: 0,
  showGridlines: true,
  selectionSummary: null,
  disabled: false,
})

const emit = defineEmits<{
  'update:headerRow': [row: number]
  'update:filters': [filters: ColumnFilter[]]
  'update:searchQuery': [query: string]
  'update:caseSensitive': [value: boolean]
  'update:exactMatch': [value: boolean]
  'update:filterSearchRows': [value: boolean]
  'step-match': [delta: number]
  'toggle-freeze': []
  'toggle-gridlines': []
  'jump-top': []
  'clear-all': []
}>()

const searchInput = ref<HTMLInputElement | null>(null)
const popoverWrap = ref<HTMLElement | null>(null)
const valueSearchInput = ref<HTMLInputElement | null>(null)

const popoverOpen = ref(false)
const draftCol = ref(0)
const draftTab = ref<'values' | 'condition'>('values')
const valueQuery = ref('')
const draftSelected = ref<Set<string>>(new Set())
const draftConditionOp = ref<FilterOperator>('contains')
const draftConditionValue = ref('')
const draftConditionValueTo = ref('')

const VALUE_RENDER_LIMIT = 400
const shortcutHint = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘F' : 'Ctrl+F'

const filterMap = computed(() => new Map(props.filters.map((f) => [f.col, f])))
const columnMap = computed(() => new Map(props.columns.map((c) => [c.col, c])))
const activeMatch = computed(() => (props.activeMatchIndex >= 0 ? props.matches[props.activeMatchIndex] ?? null : null))
const isHeaderFrozen = computed(() => props.frozenRows > 0)

const headerRowChoices = computed(() => {
  if (!props.index || props.index.externalHeaders) return []
  const max = Math.min(10, Math.max(1, props.index.maxDataRow))
  return Array.from({ length: max }, (_, i) => i)
})

const columnValues = computed(() => {
  if (!popoverOpen.value || !props.index || !props.columns.length) return []
  return getColumnValueSummary(props.index, draftCol.value, props.headerRow)
})

const filteredColumnValues = computed(() => {
  const q = valueQuery.value.trim().toLowerCase()
  if (!q) return columnValues.value
  return columnValues.value.filter((item) => item.label.toLowerCase().includes(q) || item.value.toLowerCase().includes(q))
})

const shownColumnValues = computed(() => filteredColumnValues.value.slice(0, VALUE_RENDER_LIMIT))

const activeFilterChips = computed(() =>
  props.filters.map((f) => {
    const col = columnMap.value.get(f.col)
    return {
      col: f.col,
      text: formatFilterChip(f, col?.displayLabel ?? `列 ${f.col + 1}`),
    }
  }),
)

const conditionOperators: Array<{ group: string; items: FilterOperator[] }> = [
  { group: '文本 / 通用', items: ['contains', 'not_contains', 'equals', 'not_equals', 'starts_with', 'ends_with'] },
  { group: '数值比较', items: ['gt', 'gte', 'lt', 'lte', 'between'] },
  { group: '空值判断', items: ['is_empty', 'not_empty'] },
]

function loadDraftForColumn(col: number) {
  draftCol.value = col
  valueQuery.value = ''
  const existing = filterMap.value.get(col)
  const values = props.index ? getColumnValueSummary(props.index, col, props.headerRow) : []
  if (existing?.allowedValues !== undefined) {
    draftSelected.value = new Set(existing.allowedValues)
  } else {
    draftSelected.value = new Set(values.map((v) => v.value))
  }
  if (existing?.condition) {
    draftConditionOp.value = existing.condition.op
    draftConditionValue.value = existing.condition.value ?? ''
    draftConditionValueTo.value = existing.condition.valueTo ?? ''
  } else {
    const colInfo = columnMap.value.get(col)
    draftConditionOp.value = colInfo?.isNumeric ? 'gte' : 'contains'
    draftConditionValue.value = ''
    draftConditionValueTo.value = ''
  }
  draftTab.value = existing?.condition && existing.allowedValues === undefined ? 'condition' : 'values'
}

function openFilterPopover(col?: number) {
  if (props.disabled || !props.columns.length) return
  if (popoverOpen.value && col === undefined) {
    popoverOpen.value = false
    return
  }
  const targetCol = col
    ?? (props.preferredColumn != null && columnMap.value.has(props.preferredColumn) ? props.preferredColumn : undefined)
    ?? props.filters[0]?.col
    ?? props.columns[0]!.col
  loadDraftForColumn(targetCol)
  popoverOpen.value = true
  nextTick(() => {
    if (draftTab.value === 'values') valueSearchInput.value?.focus({ preventScroll: true })
  })
}

function onSelectDraftColumn(col: number) {
  loadDraftForColumn(col)
}

function toggleValue(val: string) {
  const next = new Set(draftSelected.value)
  if (next.has(val)) next.delete(val)
  else next.add(val)
  draftSelected.value = next
}

function selectAllVisibleValues() {
  const next = new Set(draftSelected.value)
  for (const item of filteredColumnValues.value) next.add(item.value)
  draftSelected.value = next
}

function invertVisibleValues() {
  const next = new Set(draftSelected.value)
  for (const item of filteredColumnValues.value) {
    if (next.has(item.value)) next.delete(item.value)
    else next.add(item.value)
  }
  draftSelected.value = next
}

function selectOnlyNonEmptyValues() {
  const next = new Set<string>()
  for (const item of columnValues.value) {
    if (!item.empty) next.add(item.value)
  }
  draftSelected.value = next
}

function applyDraftFilter() {
  const allValues = columnValues.value
  const nextFilter: ColumnFilter = { col: draftCol.value }

  if (draftTab.value === 'values') {
    const allSelected = allValues.length > 0 && allValues.every((item) => draftSelected.value.has(item.value))
    if (!allSelected) {
      nextFilter.allowedValues = allValues
        .filter((item) => draftSelected.value.has(item.value))
        .map((item) => item.value)
    }
    // 保留该列已有条件（若用户先前同时设了条件，此处以当前页签为主避免隐形条件困惑）
  } else {
    const cond = {
      op: draftConditionOp.value,
      value: draftConditionValue.value,
      valueTo: draftConditionValueTo.value,
    }
    if (isConditionEffective(cond)) {
      nextFilter.condition = cond
    }
  }

  const others = props.filters.filter((f) => f.col !== draftCol.value)
  const effective = nextFilter.allowedValues !== undefined || isConditionEffective(nextFilter.condition)
  emit('update:filters', effective ? [...others, nextFilter] : others)
  popoverOpen.value = false
}

function removeColumnFilter(col: number) {
  emit('update:filters', props.filters.filter((f) => f.col !== col))
  if (popoverOpen.value && draftCol.value === col) popoverOpen.value = false
}

function onSearchKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.isComposing) {
    event.preventDefault()
    emit('step-match', event.shiftKey ? -1 : 1)
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    if (props.searchQuery) {
      emit('update:searchQuery', '')
    } else {
      searchInput.value?.blur()
    }
  }
}

function formatNumber(n: number): string {
  if (!Number.isFinite(n)) return '0'
  const rounded = Math.abs(n) >= 1000 ? Math.round(n * 100) / 100 : Math.round(n * 10000) / 10000
  return rounded.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
}

function onOutsidePointerDown(event: PointerEvent) {
  if (!popoverOpen.value) return
  if (!popoverWrap.value?.contains(event.target as Node)) {
    popoverOpen.value = false
  }
}

function onWindowKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && popoverOpen.value) {
    event.preventDefault()
    event.stopImmediatePropagation()
    popoverOpen.value = false
  }
}

function focusSearch() {
  searchInput.value?.focus()
  searchInput.value?.select()
}

function closePopover() {
  popoverOpen.value = false
}

watch(() => props.index, () => {
  popoverOpen.value = false
})

onMounted(() => {
  window.addEventListener('pointerdown', onOutsidePointerDown)
  window.addEventListener('keydown', onWindowKeydown, true)
})
onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', onOutsidePointerDown)
  window.removeEventListener('keydown', onWindowKeydown, true)
})

defineExpose({ focusSearch, closePopover, isPopoverOpen: () => popoverOpen.value, isSearchFocused: () => document.activeElement === searchInput.value })
</script>

<template>
  <div class="workbook-toolbar shrink-0 border-b border-line bg-[#fafaf9] px-3 py-1.5 sm:px-4" role="toolbar" aria-label="表格查看工具导航">
    <div class="flex flex-wrap items-center gap-1.5">
      <!-- 1. 搜索区 -->
      <div class="flex min-w-0 items-center gap-1">
        <label
          class="group/search flex h-7 w-[200px] min-w-0 cursor-text items-center gap-1.5 rounded-lg border border-line bg-white px-2 transition hover:border-ink/25 focus-within:border-ink/40 focus-within:shadow-[0_0_0_3px_rgb(11_11_12/0.045)] sm:w-[248px]"
        >
          <Search class="size-3.5 shrink-0 text-faint transition-colors group-focus-within/search:text-ink/70" aria-hidden="true" />
          <input
            ref="searchInput"
            :value="searchQuery"
            type="text"
            class="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none placeholder:text-faint"
            :placeholder="`搜索单元格… (${shortcutHint})`"
            aria-label="搜索表格内容"
            :disabled="disabled"
            @input="emit('update:searchQuery', ($event.target as HTMLInputElement).value)"
            @keydown="onSearchKeydown"
          />
          <span
            v-if="searchQuery.trim()"
            class="shrink-0 rounded px-1 py-0.5 font-mono text-[10.5px] leading-none tabular-nums"
            :class="matches.length ? 'bg-black/[0.05] text-mute' : 'bg-error/10 text-error'"
            :title="activeMatch ? `当前命中 ${activeMatch.address}` : '无匹配单元格'"
          >
            <template v-if="matches.length">{{ activeMatchIndex + 1 }}/{{ matches.length }}{{ matchesTruncated ? '+' : '' }}</template>
            <template v-else>0</template>
          </span>
          <button
            v-if="searchQuery"
            type="button"
            class="flex size-4 shrink-0 items-center justify-center rounded text-faint transition hover:bg-black/[0.06] hover:text-ink"
            title="清空搜索"
            aria-label="清空搜索"
            @click.prevent="emit('update:searchQuery', '')"
          >
            <X class="size-3" />
          </button>
        </label>

        <div class="flex items-center overflow-hidden rounded-lg border border-line bg-white">
          <button
            type="button"
            class="tb-step-btn"
            :disabled="disabled || !matches.length"
            title="上一处（Shift+Enter）"
            aria-label="上一个匹配项"
            @click="emit('step-match', -1)"
          >
            <ChevronUp class="size-3.5" />
          </button>
          <button
            type="button"
            class="tb-step-btn border-l border-line"
            :disabled="disabled || !matches.length"
            title="下一处（Enter）"
            aria-label="下一个匹配项"
            @click="emit('step-match', 1)"
          >
            <ChevronDown class="size-3.5" />
          </button>
        </div>

        <button
          type="button"
          class="tb-btn font-mono text-[11px]"
          :class="{ 'is-active': caseSensitive }"
          :disabled="disabled"
          title="区分大小写"
          :aria-pressed="caseSensitive"
          @click="emit('update:caseSensitive', !caseSensitive)"
        >
          Aa
        </button>
        <button
          type="button"
          class="tb-btn"
          :class="{ 'is-active': exactMatch }"
          :disabled="disabled"
          title="整格完全匹配"
          :aria-pressed="exactMatch"
          @click="emit('update:exactMatch', !exactMatch)"
        >
          整格
        </button>
        <button
          type="button"
          class="tb-btn"
          :class="{ 'is-active': filterSearchRows }"
          :disabled="disabled"
          title="开启后只保留包含搜索关键词的行"
          :aria-pressed="filterSearchRows"
          @click="emit('update:filterSearchRows', !filterSearchRows)"
        >
          <ListFilter class="size-3.5" />
          <span class="hidden md:inline">仅看匹配行</span>
        </button>
      </div>

      <span class="mx-0.5 hidden h-4 w-px bg-line sm:inline-block" aria-hidden="true" />

      <!-- 2. 列过滤（筛选）区 -->
      <div ref="popoverWrap" class="relative flex items-center gap-1">
        <button
          type="button"
          class="tb-btn"
          :class="{ 'is-active': filters.length > 0 || popoverOpen }"
          :disabled="disabled || !columns.length"
          :aria-expanded="popoverOpen"
          aria-haspopup="dialog"
          title="按列多选值或条件过滤行"
          @click="openFilterPopover()"
        >
          <Filter class="size-3.5" />
          <span>列筛选</span>
          <span
            v-if="filters.length"
            class="ml-0.5 inline-flex min-w-[16px] items-center justify-center rounded-full px-1 text-[10px] font-semibold leading-4 tabular-nums"
            :class="filters.length > 0 || popoverOpen ? 'bg-white/20 text-white' : 'bg-ink text-white'"
          >{{ filters.length }}</span>
        </button>

        <label
          v-if="headerRowChoices.length > 1"
          class="flex h-7 items-center gap-1 rounded-lg border border-line bg-white px-2 text-[11.5px] text-mute"
          title="指定哪一行作为筛选表头，表头及上方行不会被过滤隐藏"
        >
          <span class="hidden lg:inline">表头</span>
          <select
            :value="headerRow"
            class="cursor-pointer bg-transparent text-xs font-medium text-ink outline-none"
            aria-label="选择表头行"
            :disabled="disabled"
            @change="emit('update:headerRow', Number(($event.target as HTMLSelectElement).value))"
          >
            <option v-for="r in headerRowChoices" :key="r" :value="r">第 {{ r + 1 }} 行</option>
          </select>
        </label>

        <!-- 列筛选弹出面板 -->
        <div
          v-if="popoverOpen"
          role="dialog"
          aria-label="列筛选设置"
          class="absolute left-0 top-[calc(100%+6px)] z-50 w-[340px] max-w-[calc(100vw-2rem)] animate-pop rounded-2xl border border-line bg-white p-3 shadow-[0_14px_36px_rgba(0,0,0,0.12),0_2px_6px_rgba(0,0,0,0.05)]"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-semibold text-ink">列筛选</span>
            <button type="button" class="flex size-6 items-center justify-center rounded-md text-faint transition hover:bg-paper hover:text-ink" aria-label="关闭列筛选" @click="popoverOpen = false">
              <X class="size-3.5" />
            </button>
          </div>

          <div class="mt-2">
            <label class="mb-1 block text-[11px] text-faint">选择筛选列</label>
            <select
              :value="draftCol"
              class="h-8 w-full rounded-lg border border-line bg-paper/50 px-2.5 text-xs font-medium text-ink outline-none transition focus:border-ink/40 focus:bg-white"
              aria-label="选择要筛选的列"
              @change="onSelectDraftColumn(Number(($event.target as HTMLSelectElement).value))"
            >
              <option v-for="col in columns" :key="col.col" :value="col.col">
                {{ filterMap.has(col.col) ? '● ' : '' }}{{ col.displayLabel }}
              </option>
            </select>
          </div>

          <div class="mt-2.5 grid grid-cols-2 gap-1 rounded-xl bg-paper p-0.5 text-xs">
            <button
              type="button"
              class="rounded-lg py-1 font-medium transition"
              :class="draftTab === 'values' ? 'bg-white text-ink shadow-xs' : 'text-mute hover:text-ink'"
              @click="draftTab = 'values'"
            >
              按值多选
            </button>
            <button
              type="button"
              class="rounded-lg py-1 font-medium transition"
              :class="draftTab === 'condition' ? 'bg-white text-ink shadow-xs' : 'text-mute hover:text-ink'"
              @click="draftTab = 'condition'"
            >
              按条件筛选
            </button>
          </div>

          <!-- 按值多选 -->
          <div v-if="draftTab === 'values'" class="mt-2.5">
            <label class="flex h-8 items-center gap-1.5 rounded-lg border border-line bg-paper/60 px-2.5 transition focus-within:border-ink/35 focus-within:bg-white">
              <Search class="size-3.5 shrink-0 text-faint" aria-hidden="true" />
              <input
                ref="valueSearchInput"
                v-model="valueQuery"
                type="text"
                class="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none placeholder:text-faint"
                placeholder="搜索该列候选值…"
                aria-label="搜索候选值"
              />
              <button v-if="valueQuery" type="button" class="text-faint hover:text-ink" aria-label="清空候选搜索" @click.prevent="valueQuery = ''">
                <X class="size-3" />
              </button>
            </label>

            <div class="mt-2 flex items-center gap-2 text-[11px] text-mute">
              <button type="button" class="hover:text-ink hover:underline" @click="selectAllVisibleValues">全选</button>
              <button type="button" class="hover:text-ink hover:underline" @click="invertVisibleValues">反选</button>
              <button type="button" class="hover:text-ink hover:underline" @click="selectOnlyNonEmptyValues">仅非空</button>
              <span class="ml-auto tabular-nums text-faint">已选 {{ draftSelected.size }}/{{ columnValues.length }}</span>
            </div>

            <div class="mt-1.5 max-h-[212px] overflow-y-auto rounded-xl border border-line/80 p-1">
              <template v-if="shownColumnValues.length">
                <button
                  v-for="item in shownColumnValues"
                  :key="item.value"
                  type="button"
                  class="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition hover:bg-paper"
                  @click="toggleValue(item.value)"
                >
                  <span
                    class="flex size-4 shrink-0 items-center justify-center rounded border transition"
                    :class="draftSelected.has(item.value) ? 'border-ink bg-ink text-white' : 'border-line bg-white'"
                  >
                    <Check v-if="draftSelected.has(item.value)" class="size-3 stroke-[2.5]" />
                  </span>
                  <span class="min-w-0 flex-1 truncate" :class="item.empty ? 'italic text-faint' : 'text-ink'" :title="item.label">{{ item.label }}</span>
                  <span class="shrink-0 text-[11px] tabular-nums text-faint">{{ item.count }}</span>
                </button>
                <p v-if="filteredColumnValues.length > VALUE_RENDER_LIMIT" class="px-2 py-1.5 text-center text-[11px] text-faint">
                  仅展示前 {{ VALUE_RENDER_LIMIT }} 项（共 {{ filteredColumnValues.length }} 项），可搜索缩小范围或改用「按条件筛选」
                </p>
              </template>
              <p v-else class="py-6 text-center text-xs text-faint">没有匹配的候选值</p>
            </div>
          </div>

          <!-- 按条件筛选 -->
          <div v-else class="mt-2.5 space-y-2.5">
            <div>
              <label class="mb-1 block text-[11px] text-faint">筛选条件</label>
              <select
                v-model="draftConditionOp"
                class="h-8 w-full rounded-lg border border-line bg-paper/50 px-2.5 text-xs text-ink outline-none focus:border-ink/40 focus:bg-white"
                aria-label="筛选条件类型"
              >
                <optgroup v-for="group in conditionOperators" :key="group.group" :label="group.group">
                  <option v-for="op in group.items" :key="op" :value="op">{{ FILTER_OPERATOR_LABELS[op] }}</option>
                </optgroup>
              </select>
            </div>

            <div v-if="draftConditionOp !== 'is_empty' && draftConditionOp !== 'not_empty'" class="space-y-2">
              <input
                v-model="draftConditionValue"
                type="text"
                class="h-8 w-full rounded-lg border border-line bg-white px-2.5 text-xs text-ink outline-none placeholder:text-faint focus:border-ink/40"
                :placeholder="draftConditionOp === 'between' ? '最小值（含）' : '输入比较值…'"
                aria-label="筛选值"
                @keydown.enter.prevent="applyDraftFilter"
              />
              <input
                v-if="draftConditionOp === 'between'"
                v-model="draftConditionValueTo"
                type="text"
                class="h-8 w-full rounded-lg border border-line bg-white px-2.5 text-xs text-ink outline-none placeholder:text-faint focus:border-ink/40"
                placeholder="最大值（含）"
                aria-label="筛选上限值"
                @keydown.enter.prevent="applyDraftFilter"
              />
            </div>
            <p v-else class="rounded-lg bg-paper/70 px-2.5 py-2 text-[11.5px] text-mute">
              {{ draftConditionOp === 'is_empty' ? '仅显示该列为空白的行。' : '仅显示该列包含非空内容的行。' }}
            </p>
          </div>

          <div class="mt-3 flex items-center gap-1.5 border-t border-line pt-2.5">
            <button
              v-if="filterMap.has(draftCol)"
              type="button"
              class="rounded-lg px-2 py-1 text-xs text-error transition hover:bg-error/5"
              @click="removeColumnFilter(draftCol)"
            >
              清除此列
            </button>
            <div class="ml-auto flex items-center gap-1.5">
              <button type="button" class="btn-line !h-7 !px-3 !py-0 text-xs" @click="popoverOpen = false">取消</button>
              <button type="button" class="btn-ink !h-7 !px-3.5 !py-0 text-xs" @click="applyDraftFilter">应用筛选</button>
            </div>
          </div>
        </div>
      </div>

      <!-- 3. 视图工具导航（仅 Univer 原样式预览模式） -->
      <template v-if="viewTools">
        <span class="mx-0.5 hidden h-4 w-px bg-line sm:inline-block" aria-hidden="true" />
        <div class="flex items-center gap-1">
          <button
            type="button"
            class="tb-btn"
            :class="{ 'is-active': isHeaderFrozen }"
            :disabled="disabled"
            :title="isHeaderFrozen ? `取消冻结（当前冻结前 ${frozenRows} 行）` : `冻结前 ${headerRow + 1} 行表头`"
            :aria-pressed="isHeaderFrozen"
            @click="emit('toggle-freeze')"
          >
            <PanelTop class="size-3.5" />
            <span class="hidden lg:inline">{{ isHeaderFrozen ? '取消冻结' : '冻结表头' }}</span>
          </button>
          <button
            type="button"
            class="tb-btn"
            :class="{ 'is-active': showGridlines }"
            :disabled="disabled"
            :title="showGridlines ? '隐藏网格线' : '显示网格线'"
            :aria-pressed="showGridlines"
            @click="emit('toggle-gridlines')"
          >
            <Grid3x3 class="size-3.5" />
            <span class="hidden lg:inline">网格线</span>
          </button>
          <button
            type="button"
            class="tb-btn"
            :disabled="disabled"
            title="回到顶部单元格 A1"
            @click="emit('jump-top')"
          >
            <ArrowUpToLine class="size-3.5" />
            <span class="hidden xl:inline">顶部</span>
          </button>
        </div>
      </template>

      <!-- 4. 右侧状态汇总：命中单元格地址 / 选区统计 / 筛选行数 -->
      <div class="ml-auto flex items-center gap-1.5 text-[11.5px] text-mute">
        <span
          v-if="activeMatch && viewTools"
          class="hidden rounded-md bg-paper px-1.5 py-0.5 font-mono text-[11px] text-ink xl:inline"
          :title="`当前命中 ${activeMatch.address}: ${activeMatch.text}`"
        >
          {{ activeMatch.address }}
        </span>

        <span
          v-if="selectionSummary"
          class="hidden items-center gap-1.5 rounded-md bg-paper px-2 py-0.5 text-[11px] tabular-nums text-mute xl:inline-flex"
        >
          <span>计数 {{ selectionSummary.nonEmptyCount }}</span>
          <template v-if="selectionSummary.numericCount > 0">
            <span class="text-line">·</span>
            <span>求和 <b class="font-medium text-ink">{{ formatNumber(selectionSummary.sum) }}</b></span>
            <span class="text-line">·</span>
            <span>均值 {{ formatNumber(selectionSummary.avg) }}</span>
          </template>
        </span>

        <template v-if="hasActiveFilter">
          <span
            class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums"
            :class="visibleDataRows ? 'bg-ink/8 text-ink' : 'bg-amber-100 text-amber-800'"
          >
            显示 {{ visibleDataRows }} / {{ totalDataRows }} 行
          </span>
          <button
            type="button"
            class="tb-btn !h-6 !px-2 text-[11px]"
            title="清空全部筛选与搜索过滤"
            @click="emit('clear-all')"
          >
            <RotateCcw class="size-3" />
            <span>重置</span>
          </button>
        </template>
      </div>
    </div>

    <!-- 已激活的列筛选标签条 -->
    <div v-if="activeFilterChips.length" class="mt-1.5 flex flex-wrap items-center gap-1.5 border-t border-line/70 pt-1.5">
      <span class="text-[11px] text-faint">已筛选：</span>
      <div
        v-for="chip in activeFilterChips"
        :key="chip.col"
        class="inline-flex max-w-[260px] items-center gap-1 rounded-full border border-ink/15 bg-white py-0.5 pl-2.5 pr-1 text-[11.5px] text-ink shadow-2xs"
      >
        <button
          type="button"
          class="min-w-0 truncate text-left hover:underline"
          :title="`点击修改筛选：${chip.text}`"
          @click="openFilterPopover(chip.col)"
        >
          {{ chip.text }}
        </button>
        <button
          type="button"
          class="flex size-4 shrink-0 items-center justify-center rounded-full text-faint transition hover:bg-black/[0.07] hover:text-ink"
          :aria-label="`移除筛选 ${chip.text}`"
          @click="removeColumnFilter(chip.col)"
        >
          <X class="size-3" />
        </button>
      </div>
      <button
        type="button"
        class="inline-flex h-5 items-center gap-0.5 rounded-full border border-dashed border-line px-2 text-[11px] text-mute transition hover:border-ink/30 hover:text-ink"
        @click="openFilterPopover()"
      >
        <Plus class="size-3" />添加
      </button>
    </div>
  </div>
</template>

<style scoped>
.tb-btn {
  display: inline-flex;
  height: 28px;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--color-line);
  border-radius: 8px;
  background: #fff;
  padding: 0 8px;
  font-size: 12px;
  color: var(--color-mute);
  white-space: nowrap;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.tb-btn:hover:not(:disabled) {
  border-color: rgb(11 11 12 / 0.25);
  background: var(--color-paper);
  color: var(--color-ink);
}
.tb-btn.is-active {
  border-color: var(--color-ink);
  background: var(--color-ink);
  color: #fff;
}
.tb-btn.is-active:hover:not(:disabled) {
  background: rgb(11 11 12 / 0.86);
  color: #fff;
}
.tb-btn:disabled {
  cursor: not-allowed;
  opacity: 0.42;
}
.tb-step-btn {
  display: inline-flex;
  height: 26px;
  width: 24px;
  align-items: center;
  justify-content: center;
  color: var(--color-mute);
  transition: background-color 120ms ease, color 120ms ease;
}
.tb-step-btn:hover:not(:disabled) {
  background: var(--color-paper);
  color: var(--color-ink);
}
.tb-step-btn:disabled {
  cursor: not-allowed;
  opacity: 0.35;
}
</style>
