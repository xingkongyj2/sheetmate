import type { ICellData, IRange, IStyleData, IWorkbookData, IWorksheetData, Nullable } from '@univerjs/core'

export type FilterOperator =
  | 'contains'
  | 'not_contains'
  | 'equals'
  | 'not_equals'
  | 'starts_with'
  | 'ends_with'
  | 'gt'
  | 'gte'
  | 'lt'
  | 'lte'
  | 'between'
  | 'is_empty'
  | 'not_empty'

export interface FilterCondition {
  op: FilterOperator
  value?: string
  valueTo?: string
}

export interface ColumnFilter {
  col: number
  /** 按值多选：存在时仅保留值在该数组内的行（空单元格用 '' 表示） */
  allowedValues?: string[]
  /** 按条件筛选 */
  condition?: FilterCondition
}

export interface SearchOptions {
  query: string
  caseSensitive?: boolean
  exactMatch?: boolean
  filterRows?: boolean
}

export interface IndexedCell {
  text: string
  rawText: string
  numValue?: number
  empty: boolean
  formula?: string
}

export interface SheetIndex {
  rowCount: number
  colCount: number
  maxDataRow: number
  maxDataCol: number
  nativeHiddenRows: Set<number>
  defaultHeaderRow: number
  cells: Map<number, Map<number, IndexedCell>>
  merges: IRange[]
  /** 分页数据预览模式：表头位于虚拟行 -1，数据行从 0 开始 */
  externalHeaders?: string[]
}

export interface ColumnOption {
  col: number
  letter: string
  label: string
  displayLabel: string
  isNumeric: boolean
}

export interface ColumnValueItem {
  value: string
  label: string
  count: number
  empty: boolean
}

export interface SearchMatch {
  row: number
  col: number
  address: string
  text: string
}

export interface FilterEvaluation {
  hiddenRows: Set<number>
  totalDataRows: number
  visibleDataRows: number
  hasActiveFilter: boolean
}

export interface SelectionSummary {
  cellCount: number
  nonEmptyCount: number
  numericCount: number
  sum: number
  avg: number
}

export const FILTER_OPERATOR_LABELS: Record<FilterOperator, string> = {
  contains: '包含',
  not_contains: '不包含',
  equals: '等于',
  not_equals: '不等于',
  starts_with: '开头是',
  ends_with: '结尾是',
  gt: '大于 (>)',
  gte: '大于等于 (≥)',
  lt: '小于 (<)',
  lte: '小于等于 (≤)',
  between: '介于',
  is_empty: '为空',
  not_empty: '非空',
}

/** 0 -> A, 25 -> Z, 26 -> AA */
export function columnLetter(col: number): string {
  let n = col + 1
  let out = ''
  while (n > 0) {
    const rem = (n - 1) % 26
    out = String.fromCharCode(65 + rem) + out
    n = Math.floor((n - 1) / 26)
  }
  return out
}

function isDateFormat(pattern?: string): boolean {
  if (!pattern) return false
  const cleaned = pattern.replace(/"[^"]*"/g, '').replace(/\[[^\]]*\]/g, '').replace(/\\./g, '')
  if (!/[ymdhs]/i.test(cleaned)) return false
  if (/^[#0.,%?E+\-\s();]+$/i.test(cleaned)) return false
  return /(?:yy|dd|mm|yyyy|年|月|日)/i.test(cleaned) || /h+:mm/i.test(cleaned)
}

function formatExcelDateSerial(serial1900: number): string {
  const ms = Math.round((serial1900 - 25569) * 86_400_000)
  const date = new Date(ms)
  if (Number.isNaN(date.getTime())) return String(serial1900)
  const y = date.getUTCFullYear()
  const m = String(date.getUTCMonth() + 1).padStart(2, '0')
  const d = String(date.getUTCDate()).padStart(2, '0')
  const hh = date.getUTCHours()
  const mm = date.getUTCMinutes()
  const ss = date.getUTCSeconds()
  if (hh === 0 && mm === 0 && ss === 0) return `${y}-${m}-${d}`
  return `${y}-${m}-${d} ${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}:${String(ss).padStart(2, '0')}`
}

function resolveStyle(workbook: IWorkbookData, styleRef: Nullable<string | IStyleData>): IStyleData | undefined {
  if (!styleRef) return undefined
  if (typeof styleRef === 'string') return workbook.styles?.[styleRef] ?? undefined
  return styleRef
}

function extractFormula(cell: ICellData | undefined): string | undefined {
  if (!cell) return undefined
  if (typeof cell.f === 'string' && cell.f.trim()) {
    return cell.f.startsWith('=') ? cell.f : `=${cell.f}`
  }
  const custom = cell.custom as { excelFormula?: unknown } | undefined
  if (typeof custom?.excelFormula === 'string' && custom.excelFormula.trim()) {
    return custom.excelFormula
  }
  return undefined
}

function indexCell(cell: ICellData | undefined, workbook: IWorkbookData, date1904: boolean): IndexedCell {
  const formula = extractFormula(cell)
  const raw = cell?.v
  if (raw === undefined || raw === null || raw === '') {
    return { text: '', rawText: '', empty: !formula, formula }
  }
  if (typeof raw === 'boolean' || cell?.t === 3) {
    const label = raw ? 'TRUE' : 'FALSE'
    return { text: label, rawText: label, empty: false, formula }
  }
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    const style = resolveStyle(workbook, cell?.s)
    const dateFmt = isDateFormat(style?.n?.pattern)
    const normalized = dateFmt && date1904 ? raw + 1462 : raw
    if (dateFmt && normalized >= 1 && normalized < 2_958_466) {
      const formatted = formatExcelDateSerial(normalized)
      return { text: formatted, rawText: String(raw), empty: false, formula }
    }
    const clean = Object.is(raw, -0) ? 0 : raw
    const text = String(clean)
    return { text, rawText: text, numValue: clean, empty: false, formula }
  }
  const text = String(raw)
  const parsedNum = parseLooseNumber(text)
  return {
    text,
    rawText: text,
    numValue: parsedNum,
    empty: text.length === 0 && !formula,
    formula,
  }
}

export function parseLooseNumber(raw: string): number | undefined {
  const cleaned = raw.trim().replace(/[,，\s]/g, '').replace(/^[¥$€£]/, '').replace(/%$/, '')
  if (!cleaned || !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(cleaned)) return undefined
  const num = Number(cleaned)
  return Number.isFinite(num) ? num : undefined
}

/** 自动推断表头行：跳过顶部的空行和跨多列大标题行，找到第一个包含多列文本字段的行 */
export function detectHeaderRow(
  cells: Map<number, Map<number, IndexedCell>>,
  maxDataRow: number,
  merges: IRange[] = [],
  nativeHiddenRows: Set<number> = new Set(),
): number {
  const limit = Math.min(maxDataRow, 15)
  let firstNonEmpty = 0
  let seenNonEmpty = false
  let bestRow = -1
  let bestScore = -1

  for (let r = 0; r < limit; r++) {
    if (nativeHiddenRows.has(r)) continue
    const row = cells.get(r)
    if (!row || row.size === 0) continue
    if (!seenNonEmpty) {
      firstNonEmpty = r
      seenNonEmpty = true
    }

    const nonEmptyCells = [...row.values()].filter((c) => !c.empty && c.text.trim().length > 0)
    if (nonEmptyCells.length === 0) continue

    // 跳过整行大合并标题（仅 1 个有值单元格且横向跨 >= 3 列）
    if (nonEmptyCells.length === 1) {
      const wideMerge = merges.some((m) => m.startRow <= r && m.endRow >= r && (m.endColumn - m.startColumn) >= 2)
      if (wideMerge) continue
    }

    if (nonEmptyCells.length < 2) continue

    let stringCount = 0
    let shortCount = 0
    const distinct = new Set<string>()
    for (const c of nonEmptyCells) {
      const t = c.text.trim()
      distinct.add(t.toLowerCase())
      if (c.numValue === undefined) stringCount++
      if (t.length <= 24) shortCount++
    }
    const stringRatio = stringCount / nonEmptyCells.length
    const distinctRatio = distinct.size / nonEmptyCells.length
    const shortRatio = shortCount / nonEmptyCells.length

    // 优先选择列数多、文本占比高、列名互不重复、位置靠前的行
    const score =
      nonEmptyCells.length * 1.4 +
      stringRatio * 6 +
      distinctRatio * 4 +
      shortRatio * 2 -
      r * 0.45

    if (stringRatio >= 0.5 && score > bestScore) {
      bestScore = score
      bestRow = r
    }
  }

  return bestRow >= 0 ? bestRow : firstNonEmpty
}

function getSingleSheet(workbook: IWorkbookData): Partial<IWorksheetData> | null {
  const firstId = workbook.sheetOrder[0]
  return (firstId ? workbook.sheets[firstId] : Object.values(workbook.sheets)[0]) ?? null
}

/** 从单表 Univer 快照构建轻量内存索引，供搜索与列过滤毫秒级响应 */
export function buildSheetIndex(workbook: IWorkbookData): SheetIndex {
  const sheet = getSingleSheet(workbook)
  const nativeHiddenRows = new Set<number>()
  const cells = new Map<number, Map<number, IndexedCell>>()
  if (!sheet) {
    return { rowCount: 0, colCount: 0, maxDataRow: 0, maxDataCol: 0, nativeHiddenRows, defaultHeaderRow: 0, cells, merges: [] }
  }

  const date1904 = workbook.dateSystem === 'date1904'
  const rowData = sheet.rowData ?? {}
  for (const [rKey, meta] of Object.entries(rowData)) {
    const r = Number(rKey)
    if (Number.isInteger(r) && r >= 0 && meta?.hd === 1) nativeHiddenRows.add(r)
  }

  const cellData = sheet.cellData ?? {}
  let maxDataRow = 0
  let maxDataCol = 0
  for (const [rKey, rowObj] of Object.entries(cellData)) {
    if (!rowObj) continue
    const r = Number(rKey)
    if (!Number.isInteger(r) || r < 0) continue
    let rowMap: Map<number, IndexedCell> | undefined
    for (const [cKey, rawCell] of Object.entries(rowObj)) {
      if (!rawCell) continue
      const c = Number(cKey)
      if (!Number.isInteger(c) || c < 0) continue
      const indexed = indexCell(rawCell, workbook, date1904)
      if (indexed.empty) continue
      if (!rowMap) {
        rowMap = new Map()
        cells.set(r, rowMap)
      }
      rowMap.set(c, indexed)
      if (r + 1 > maxDataRow) maxDataRow = r + 1
      if (c + 1 > maxDataCol) maxDataCol = c + 1
    }
  }

  const merges = sheet.mergeData ?? []
  const defaultHeaderRow = detectHeaderRow(cells, maxDataRow, merges, nativeHiddenRows)

  return {
    rowCount: Math.max(sheet.rowCount ?? 0, maxDataRow),
    colCount: Math.max(sheet.columnCount ?? 0, maxDataCol),
    maxDataRow,
    maxDataCol,
    nativeHiddenRows,
    defaultHeaderRow,
    cells,
    merges,
  }
}

/** 从分页数据预览（columns + rows）构建索引 */
export function buildDataPageIndex(columns: string[], rows: unknown[][]): SheetIndex {
  const cells = new Map<number, Map<number, IndexedCell>>()
  for (let r = 0; r < rows.length; r++) {
    const src = rows[r]
    if (!src) continue
    let rowMap: Map<number, IndexedCell> | undefined
    for (let c = 0; c < columns.length; c++) {
      const val = src[c]
      if (val === null || val === undefined || val === '') continue
      const text = typeof val === 'number'
        ? (Number.isInteger(val) ? String(val) : String(Math.round(val * 10000) / 10000))
        : String(val)
      const numValue = typeof val === 'number' && Number.isFinite(val) ? val : parseLooseNumber(text)
      if (!rowMap) {
        rowMap = new Map()
        cells.set(r, rowMap)
      }
      rowMap.set(c, { text, rawText: String(val), numValue, empty: text.length === 0 })
    }
  }
  return {
    rowCount: rows.length,
    colCount: columns.length,
    maxDataRow: rows.length,
    maxDataCol: columns.length,
    nativeHiddenRows: new Set(),
    defaultHeaderRow: -1,
    cells,
    merges: [],
    externalHeaders: columns,
  }
}

/** 获取所有可选筛选列及其表头名称 */
export function getColumnOptions(index: SheetIndex, headerRow: number): ColumnOption[] {
  const out: ColumnOption[] = []
  const dataStart = index.externalHeaders ? 0 : headerRow + 1
  const sampleEnd = Math.min(index.maxDataRow, dataStart + 60)

  for (let c = 0; c < index.maxDataCol; c++) {
    const letter = columnLetter(c)
    const rawHeader = index.externalHeaders
      ? (index.externalHeaders[c] ?? '')
      : (index.cells.get(headerRow)?.get(c)?.text ?? '')
    const label = rawHeader.trim()

    let nonEmpty = 0
    let numeric = 0
    for (let r = dataStart; r < sampleEnd; r++) {
      if (index.nativeHiddenRows.has(r)) continue
      const cell = index.cells.get(r)?.get(c)
      if (!cell || cell.empty) continue
      nonEmpty++
      if (cell.numValue !== undefined) numeric++
    }

    out.push({
      col: c,
      letter,
      label: label || `列 ${letter}`,
      displayLabel: label ? `${letter} · ${label}` : `列 ${letter}`,
      isNumeric: nonEmpty > 0 && numeric / nonEmpty >= 0.6,
    })
  }
  return out
}

/** 汇总某列的去重值及计数（供按值多选使用） */
export function getColumnValueSummary(
  index: SheetIndex,
  col: number,
  headerRow: number,
): ColumnValueItem[] {
  const dataStart = index.externalHeaders ? 0 : headerRow + 1
  const counts = new Map<string, number>()

  for (let r = dataStart; r < index.maxDataRow; r++) {
    if (index.nativeHiddenRows.has(r)) continue
    const cell = index.cells.get(r)?.get(col)
    const val = !cell || cell.empty ? '' : cell.text
    counts.set(val, (counts.get(val) ?? 0) + 1)
  }

  const items: ColumnValueItem[] = []
  for (const [value, count] of counts.entries()) {
    items.push({
      value,
      label: value === '' ? '（空白）' : value,
      count,
      empty: value === '',
    })
  }

  items.sort((a, b) => {
    if (a.empty !== b.empty) return a.empty ? 1 : -1
    return a.value.localeCompare(b.value, 'zh-CN', { numeric: true })
  })
  return items
}

function matchesCondition(cell: IndexedCell | undefined, condition: FilterCondition): boolean {
  const text = !cell || cell.empty ? '' : cell.text
  const trimmed = text.trim()
  const isEmpty = trimmed.length === 0

  switch (condition.op) {
    case 'is_empty':
      return isEmpty
    case 'not_empty':
      return !isEmpty
    case 'contains': {
      const needle = (condition.value ?? '').trim().toLowerCase()
      if (!needle) return true
      return text.toLowerCase().includes(needle)
    }
    case 'not_contains': {
      const needle = (condition.value ?? '').trim().toLowerCase()
      if (!needle) return true
      return !text.toLowerCase().includes(needle)
    }
    case 'equals': {
      const target = (condition.value ?? '').trim()
      if (!target) return true
      const numTarget = parseLooseNumber(target)
      if (numTarget !== undefined && cell?.numValue !== undefined) {
        return Math.abs(cell.numValue - numTarget) <= 1e-9 * Math.max(1, Math.abs(cell.numValue), Math.abs(numTarget))
      }
      return trimmed.toLowerCase() === target.toLowerCase()
    }
    case 'not_equals': {
      const target = (condition.value ?? '').trim()
      if (!target) return true
      const numTarget = parseLooseNumber(target)
      if (numTarget !== undefined && cell?.numValue !== undefined) {
        return Math.abs(cell.numValue - numTarget) > 1e-9 * Math.max(1, Math.abs(cell.numValue), Math.abs(numTarget))
      }
      return trimmed.toLowerCase() !== target.toLowerCase()
    }
    case 'starts_with': {
      const needle = (condition.value ?? '').trim().toLowerCase()
      if (!needle) return true
      return trimmed.toLowerCase().startsWith(needle)
    }
    case 'ends_with': {
      const needle = (condition.value ?? '').trim().toLowerCase()
      if (!needle) return true
      return trimmed.toLowerCase().endsWith(needle)
    }
    case 'gt':
    case 'gte':
    case 'lt':
    case 'lte': {
      const target = parseLooseNumber(condition.value ?? '')
      if (target === undefined) return true
      const val = cell?.numValue
      if (val === undefined) return false
      if (condition.op === 'gt') return val > target
      if (condition.op === 'gte') return val >= target
      if (condition.op === 'lt') return val < target
      return val <= target
    }
    case 'between': {
      const low = parseLooseNumber(condition.value ?? '')
      const high = parseLooseNumber(condition.valueTo ?? '')
      if (low === undefined && high === undefined) return true
      const val = cell?.numValue
      if (val === undefined) return false
      const min = low !== undefined && high !== undefined ? Math.min(low, high) : low
      const max = low !== undefined && high !== undefined ? Math.max(low, high) : high
      if (min !== undefined && val < min) return false
      if (max !== undefined && val > max) return false
      return true
    }
  }
}

export function isConditionEffective(condition?: FilterCondition): boolean {
  if (!condition) return false
  if (condition.op === 'is_empty' || condition.op === 'not_empty') return true
  if (condition.op === 'between') {
    return Boolean((condition.value ?? '').trim() || (condition.valueTo ?? '').trim())
  }
  return Boolean((condition.value ?? '').trim())
}

export function isFilterEffective(filter: ColumnFilter): boolean {
  return filter.allowedValues !== undefined || isConditionEffective(filter.condition)
}

function cellMatchesSearch(
  cell: IndexedCell,
  needle: string,
  caseSensitive: boolean,
  exactMatch: boolean,
): boolean {
  const candidates = [cell.text]
  if (cell.formula && needle.startsWith('=')) candidates.push(cell.formula)
  for (const candidate of candidates) {
    const haystack = caseSensitive ? candidate : candidate.toLowerCase()
    if (exactMatch ? haystack === needle : haystack.includes(needle)) return true
  }
  return false
}

/** 计算当前所有列筛选与「仅看匹配行」搜索过滤后应当隐藏的数据行 */
export function evaluateFilters(
  index: SheetIndex,
  headerRow: number,
  filters: ColumnFilter[],
  search?: SearchOptions,
): FilterEvaluation {
  const dataStart = index.externalHeaders ? 0 : headerRow + 1
  const activeFilters = filters
    .filter(isFilterEffective)
    .map((f) => ({
      col: f.col,
      allowed: f.allowedValues !== undefined ? new Set(f.allowedValues) : null,
      condition: isConditionEffective(f.condition) ? f.condition : undefined,
    }))

  const searchQuery = search?.filterRows ? (search.query ?? '').trim() : ''
  const searchNeedle = search?.caseSensitive ? searchQuery : searchQuery.toLowerCase()
  const hasActiveFilter = activeFilters.length > 0 || searchQuery.length > 0

  const hiddenRows = new Set<number>()
  let totalDataRows = 0
  let visibleDataRows = 0

  for (let r = dataStart; r < index.maxDataRow; r++) {
    if (index.nativeHiddenRows.has(r)) continue
    totalDataRows++

    if (!hasActiveFilter) {
      visibleDataRows++
      continue
    }

    const rowMap = index.cells.get(r)
    let matched = true

    for (const f of activeFilters) {
      const cell = rowMap?.get(f.col)
      const val = !cell || cell.empty ? '' : cell.text
      if (f.allowed && !f.allowed.has(val)) {
        matched = false
        break
      }
      if (f.condition && !matchesCondition(cell, f.condition)) {
        matched = false
        break
      }
    }

    if (matched && searchQuery) {
      let rowHit = false
      if (rowMap) {
        for (const cell of rowMap.values()) {
          if (cell.empty) continue
          if (cellMatchesSearch(cell, searchNeedle, Boolean(search?.caseSensitive), Boolean(search?.exactMatch))) {
            rowHit = true
            break
          }
        }
      }
      if (!rowHit) matched = false
    }

    if (matched) visibleDataRows++
    else hiddenRows.add(r)
  }

  return { hiddenRows, totalDataRows, visibleDataRows, hasActiveFilter }
}

const MAX_SEARCH_MATCHES = 10_000

/** 在所有可见行内按阅读顺序搜索匹配单元格 */
export function searchCells(
  index: SheetIndex,
  options: SearchOptions,
  hiddenRows: Set<number> = new Set(),
): { matches: SearchMatch[]; truncated: boolean } {
  const rawQuery = options.query.trim()
  if (!rawQuery) return { matches: [], truncated: false }

  const caseSensitive = Boolean(options.caseSensitive)
  const exactMatch = Boolean(options.exactMatch)
  const needle = caseSensitive ? rawQuery : rawQuery.toLowerCase()
  const matches: SearchMatch[] = []
  let truncated = false

  for (let r = 0; r < index.maxDataRow; r++) {
    if (index.nativeHiddenRows.has(r) || hiddenRows.has(r)) continue
    const rowMap = index.cells.get(r)
    if (!rowMap || rowMap.size === 0) continue

    const cols = [...rowMap.keys()].sort((a, b) => a - b)
    for (const c of cols) {
      const cell = rowMap.get(c)!
      if (cell.empty) continue
      if (cellMatchesSearch(cell, needle, caseSensitive, exactMatch)) {
        if (matches.length >= MAX_SEARCH_MATCHES) {
          truncated = true
          return { matches, truncated }
        }
        matches.push({
          row: r,
          col: c,
          address: `${columnLetter(c)}${r + 1}`,
          text: cell.text,
        })
      }
    }
  }

  return { matches, truncated }
}

/** 将零散行号合并为最少的连续 IRange 列表，用于一次性执行 Univer 行显隐 Mutation */
export function rowsToRanges(rows: Iterable<number>, colCount: number): IRange[] {
  const sorted = [...rows].filter((r) => Number.isInteger(r) && r >= 0).sort((a, b) => a - b)
  if (!sorted.length) return []
  const endColumn = Math.max(0, colCount - 1)
  const ranges: IRange[] = []
  let start = sorted[0]!
  let prev = start

  for (let i = 1; i < sorted.length; i++) {
    const curr = sorted[i]!
    if (curr === prev) continue
    if (curr === prev + 1) {
      prev = curr
    } else {
      ranges.push({ startRow: start, endRow: prev, startColumn: 0, endColumn, rangeType: 1 })
      start = curr
      prev = curr
    }
  }
  ranges.push({ startRow: start, endRow: prev, startColumn: 0, endColumn, rangeType: 1 })
  return ranges
}

/** 生成列筛选芯片的可读摘要 */
export function formatFilterChip(filter: ColumnFilter, columnLabel: string): string {
  const parts: string[] = []
  if (filter.allowedValues !== undefined) {
    if (filter.allowedValues.length === 0) {
      parts.push('未选任何值')
    } else if (filter.allowedValues.length === 1) {
      parts.push(filter.allowedValues[0] === '' ? '（空白）' : filter.allowedValues[0]!)
    } else {
      const first = filter.allowedValues[0] === '' ? '（空白）' : filter.allowedValues[0]!
      parts.push(`${first} 等 ${filter.allowedValues.length} 项`)
    }
  }
  if (isConditionEffective(filter.condition) && filter.condition) {
    const op = filter.condition.op
    const opLabel = FILTER_OPERATOR_LABELS[op]
    if (op === 'is_empty' || op === 'not_empty') {
      parts.push(opLabel)
    } else if (op === 'between') {
      const lo = (filter.condition.value ?? '').trim() || '-∞'
      const hi = (filter.condition.valueTo ?? '').trim() || '+∞'
      parts.push(`${lo} ~ ${hi}`)
    } else {
      parts.push(`${opLabel} ${(filter.condition.value ?? '').trim()}`)
    }
  }
  return parts.length ? `${columnLabel}: ${parts.join(' 且 ')}` : columnLabel
}

/** 对选区内的可见单元格做轻量汇总统计（计数、求和、均值） */
export function summarizeSelection(
  index: SheetIndex,
  selections: IRange[],
  hiddenRows: Set<number> = new Set(),
): SelectionSummary | null {
  if (!selections.length) return null
  let cellCount = 0
  let nonEmptyCount = 0
  let numericCount = 0
  let sum = 0
  const MAX_SCAN = 20_000
  let scanned = 0

  for (const sel of selections) {
    const r1 = Math.max(0, Math.min(sel.startRow, sel.endRow))
    const r2 = Math.min(Math.max(sel.startRow, sel.endRow), Math.max(index.maxDataRow - 1, r1))
    const c1 = Math.max(0, Math.min(sel.startColumn, sel.endColumn))
    const c2 = Math.min(Math.max(sel.startColumn, sel.endColumn), Math.max(index.maxDataCol - 1, c1))

    for (let r = r1; r <= r2; r++) {
      if (index.nativeHiddenRows.has(r) || hiddenRows.has(r)) continue
      const rowMap = index.cells.get(r)
      for (let c = c1; c <= c2; c++) {
        scanned++
        if (scanned > MAX_SCAN) return null
        cellCount++
        const cell = rowMap?.get(c)
        if (!cell || cell.empty) continue
        nonEmptyCount++
        if (cell.numValue !== undefined) {
          numericCount++
          sum += cell.numValue
        }
      }
    }
  }

  if (cellCount <= 1) return null
  return {
    cellCount,
    nonEmptyCount,
    numericCount,
    sum,
    avg: numericCount > 0 ? sum / numericCount : 0,
  }
}
