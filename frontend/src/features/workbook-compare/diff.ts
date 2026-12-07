import type { IBorderData, ICellData, IColumnData, IRange, IStyleData, IWorkbookData, IWorksheetData, Nullable } from '@univerjs/core'

import type { SheetMeta } from '../workbook-preview/excel/types.ts'
import type {
  AlignedRowMeta,
  AlignMode,
  CellDiffEntry,
  DiffKind,
  DiffOptions,
  RowFilterMode,
  SheetDiffResult,
  SheetDiffStats,
  SheetPair,
} from './types.ts'

const MAX_SMART_ROWS = 25_000
const MAX_MYERS_DISTANCE = 1_500
const MAX_DP_PAIR_PRODUCT = 25_000
const MAX_DIFF_ENTRIES = 5_000
const CONTEXT_ROWS = 2
const FLOAT_EPSILON = 1e-9

interface NormalizedCell {
  empty: boolean
  kind: 'empty' | 'number' | 'string' | 'boolean'
  numValue?: number
  strValue?: string
  boolValue?: boolean
  isDate: boolean
  /** 严格单元格指纹（含类型与公式，用于判定两行是否完全一致） */
  sig: string
  /** 宽松对齐值（去首尾空白、忽略公式位移与微小浮点误差，用于智能行对齐） */
  alignText: string
  /** 给人看的可读展示值 */
  displayText: string
  /** 原始公式文本（含前导 =） */
  formula?: string
  /** 规范化公式（用于比对） */
  formulaKey?: string
}

/** 0 -> A, 25 -> Z, 26 -> AA */
export function columnLabel(col: number): string {
  let n = col + 1
  let out = ''
  while (n > 0) {
    const rem = (n - 1) % 26
    out = String.fromCharCode(65 + rem) + out
    n = Math.floor((n - 1) / 26)
  }
  return out
}

/** 规范化公式：引号外去空白、统一大写、去掉前导 =；引号内字面量原样保留 */
export function normalizeFormula(raw: string): string {
  const trimmed = raw.trim().replace(/^=+/, '')
  let out = ''
  let inQuote = false
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i]!
    if (ch === '"') {
      inQuote = !inQuote
      out += ch
    } else if (inQuote) {
      out += ch
    } else if (!/\s/.test(ch)) {
      out += ch.toUpperCase()
    }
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

function resolveStyle(workbook: IWorkbookData | null, styleRef: Nullable<string | IStyleData>): IStyleData | undefined {
  if (!styleRef) return undefined
  if (typeof styleRef === 'string') return workbook?.styles?.[styleRef] ?? undefined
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

function normalizeNumberSig(num: number): string {
  if (Object.is(num, -0) || Math.abs(num) < 1e-12) return '0'
  return String(Number(num.toPrecision(12)))
}

function normalizeCell(
  cell: ICellData | undefined,
  workbook: IWorkbookData | null,
  date1904: boolean,
): NormalizedCell {
  const formula = extractFormula(cell)
  const formulaKey = formula ? normalizeFormula(formula) : undefined
  const raw = cell?.v

  if (raw === undefined || raw === null || raw === '') {
    if (!formula) {
      return { empty: true, kind: 'empty', isDate: false, sig: '', alignText: '', displayText: '' }
    }
    return {
      empty: false,
      kind: 'empty',
      isDate: false,
      sig: `F:${formulaKey}`,
      alignText: '',
      displayText: '',
      formula,
      formulaKey,
    }
  }

  const style = resolveStyle(workbook, cell?.s)
  const dateFmt = isDateFormat(style?.n?.pattern)

  if (typeof raw === 'boolean' || cell?.t === 3) {
    const b = Boolean(raw)
    const displayText = b ? 'TRUE' : 'FALSE'
    return {
      empty: false,
      kind: 'boolean',
      boolValue: b,
      isDate: false,
      sig: `B:${b ? '1' : '0'}${formulaKey ? `|F:${formulaKey}` : ''}`,
      alignText: displayText,
      displayText,
      formula,
      formulaKey,
    }
  }

  if (typeof raw === 'number' && Number.isFinite(raw)) {
    const normalizedNum = dateFmt && date1904 ? raw + 1462 : raw
    const numSig = normalizeNumberSig(normalizedNum)
    const displayText = dateFmt && normalizedNum >= 1 && normalizedNum < 2_958_466
      ? formatExcelDateSerial(normalizedNum)
      : String(Object.is(raw, -0) ? 0 : raw)
    return {
      empty: false,
      kind: 'number',
      numValue: normalizedNum,
      isDate: dateFmt,
      sig: `${dateFmt ? 'D' : 'N'}:${numSig}${formulaKey ? `|F:${formulaKey}` : ''}`,
      alignText: dateFmt ? displayText : numSig,
      displayText,
      formula,
      formulaKey,
    }
  }

  const text = String(raw)
  return {
    empty: false,
    kind: 'string',
    strValue: text,
    isDate: false,
    sig: `S:${text}${formulaKey ? `|F:${formulaKey}` : ''}`,
    alignText: text.trim(),
    displayText: text,
    formula,
    formulaKey,
  }
}

function valuesEqual(a: NormalizedCell, b: NormalizedCell): boolean {
  if (a.kind !== b.kind) return false
  if (a.kind === 'empty') return true
  if (a.kind === 'boolean') return a.boolValue === b.boolValue
  if (a.kind === 'string') return a.strValue === b.strValue
  if (a.kind === 'number') {
    const av = a.numValue ?? 0
    const bv = b.numValue ?? 0
    if (av === bv) return true
    const scale = Math.max(1, Math.abs(av), Math.abs(bv))
    return Math.abs(av - bv) <= FLOAT_EPSILON * scale
  }
  return false
}

function alignCellsMatch(a: NormalizedCell | undefined, b: NormalizedCell | undefined): boolean {
  if (!a || !b) return false
  if (a.empty && b.empty) return true
  if (a.empty || b.empty) return false
  if (valuesEqual(a, b)) return true
  return a.alignText !== '' && a.alignText === b.alignText
}

export function compareNormalizedCells(left: NormalizedCell, right: NormalizedCell): DiffKind | null {
  if (left.empty && right.empty) return null
  if (left.empty && !right.empty) return 'added'
  if (!left.empty && right.empty) return 'deleted'
  if (!valuesEqual(left, right)) return 'modified'
  if ((left.formulaKey ?? '') !== (right.formulaKey ?? '')) return 'formula'
  return null
}

/** 根据左右工作表目录与用户手动配对构建统一 Sheet 标签列表 */
export function buildSheetPairs(
  leftSheets: SheetMeta[],
  rightSheets: SheetMeta[],
  manualPairs: Array<{ leftIndex: number; rightIndex: number }> = [],
): SheetPair[] {
  const leftVisible = leftSheets.filter((s) => s.hidden === 0)
  const rightVisible = rightSheets.filter((s) => s.hidden === 0)
  const useLeft = leftVisible.length ? leftVisible : leftSheets
  const useRight = rightVisible.length ? rightVisible : rightSheets

  const usedLeft = new Set<number>()
  const usedRight = new Set<number>()
  const pairs: SheetPair[] = []

  // 1. 用户手动配对优先
  for (const pair of manualPairs) {
    const l = leftSheets.find((s) => s.index === pair.leftIndex)
    const r = rightSheets.find((s) => s.index === pair.rightIndex)
    if (!l || !r || usedLeft.has(l.index) || usedRight.has(r.index)) continue
    usedLeft.add(l.index)
    usedRight.add(r.index)
    pairs.push({
      key: `manual:${l.index}:${r.index}`,
      kind: 'manual',
      name: l.name === r.name ? l.name : `${l.name} → ${r.name}`,
      leftIndex: l.index,
      rightIndex: r.index,
      leftName: l.name,
      rightName: r.name,
    })
  }

  // 2. 同名工作表精确配对（其次忽略首尾空白与大小写配对）
  for (const l of useLeft) {
    if (usedLeft.has(l.index)) continue
    const normLeft = l.name.trim().toLowerCase()
    const match = rightSheets.find((r) => r.name === l.name && !usedRight.has(r.index))
      ?? rightSheets.find((r) => r.name.trim().toLowerCase() === normLeft && !usedRight.has(r.index))
    if (match) {
      usedLeft.add(l.index)
      usedRight.add(match.index)
      pairs.push({
        key: `matched:${l.index}:${match.index}`,
        kind: 'matched',
        name: l.name === match.name ? l.name : `${l.name} → ${match.name}`,
        leftIndex: l.index,
        rightIndex: match.index,
        leftName: l.name,
        rightName: match.name,
      })
    }
  }

  const remainingLeft = useLeft.filter((l) => !usedLeft.has(l.index))
  const remainingRight = useRight.filter((r) => !usedRight.has(r.index))

  // 3. 若两侧各自仅剩 1 张未配对工作表（例如导出重命名了 Sheet1 -> 结果表），自动配对以便直接比对
  if (remainingLeft.length === 1 && remainingRight.length === 1) {
    const l = remainingLeft[0]!
    const r = remainingRight[0]!
    usedLeft.add(l.index)
    usedRight.add(r.index)
    pairs.push({
      key: `matched:${l.index}:${r.index}`,
      kind: 'matched',
      name: `${l.name} → ${r.name}`,
      leftIndex: l.index,
      rightIndex: r.index,
      leftName: l.name,
      rightName: r.name,
    })
  }

  // 4. 其余左表独有标为已删除、右表独有标为新增
  for (const l of useLeft) {
    if (usedLeft.has(l.index)) continue
    usedLeft.add(l.index)
    pairs.push({
      key: `deleted:${l.index}`,
      kind: 'deleted',
      name: l.name,
      leftIndex: l.index,
      rightIndex: null,
      leftName: l.name,
      rightName: null,
    })
  }

  for (const r of useRight) {
    if (usedRight.has(r.index)) continue
    usedRight.add(r.index)
    pairs.push({
      key: `added:${r.index}`,
      kind: 'added',
      name: r.name,
      leftIndex: null,
      rightIndex: r.index,
      leftName: null,
      rightName: r.name,
    })
  }

  return pairs
}

interface ExtractedRow {
  row: number
  cells: Map<number, NormalizedCell>
  sig: string
}

interface ExtractedSheet {
  workbook: IWorkbookData | null
  sheet: Partial<IWorksheetData> | null
  date1904: boolean
  rows: ExtractedRow[]
  maxRow: number
  maxCol: number
}

interface ColumnPair {
  leftCol: number
  rightCol: number
  isSerial: boolean
}

interface ColumnMapping {
  /** 用于行对齐的共享列映射（按表头匹配或位置重合） */
  alignPairs: ColumnPair[]
  /** 是否检测到表头列位移/插删列（存在 leftCol !== rightCol） */
  headerShifted: boolean
  leftHeaderRow: number
  rightHeaderRow: number
  leftToRightCol: Map<number, number>
  rightToLeftCol: Map<number, number>
}

function getSingleSheet(workbook: IWorkbookData | null): Partial<IWorksheetData> | null {
  if (!workbook) return null
  const firstId = workbook.sheetOrder[0]
  return (firstId ? workbook.sheets[firstId] : Object.values(workbook.sheets)[0]) ?? null
}

function extractSheet(workbook: IWorkbookData | null): ExtractedSheet {
  const sheet = getSingleSheet(workbook)
  if (!workbook || !sheet) {
    return { workbook: null, sheet: null, date1904: false, rows: [], maxRow: 0, maxCol: 0 }
  }
  const date1904 = workbook.dateSystem === 'date1904'
  const cellData = sheet.cellData ?? {}
  const parsedRows = new Map<number, Map<number, NormalizedCell>>()
  let maxRow = 0
  let maxCol = 0

  for (const [rKey, rowCells] of Object.entries(cellData)) {
    if (!rowCells) continue
    const r = Number(rKey)
    if (!Number.isInteger(r) || r < 0) continue
    let map: Map<number, NormalizedCell> | undefined
    for (const [cKey, rawCell] of Object.entries(rowCells)) {
      if (!rawCell) continue
      const c = Number(cKey)
      if (!Number.isInteger(c) || c < 0) continue
      const norm = normalizeCell(rawCell, workbook, date1904)
      if (norm.empty) continue
      if (!map) {
        map = new Map()
        parsedRows.set(r, map)
      }
      map.set(c, norm)
      if (r + 1 > maxRow) maxRow = r + 1
      if (c + 1 > maxCol) maxCol = c + 1
    }
  }

  const rows: ExtractedRow[] = new Array(maxRow)
  for (let r = 0; r < maxRow; r++) {
    const map = parsedRows.get(r)
    if (!map || map.size === 0) {
      rows[r] = { row: r, cells: new Map(), sig: '' }
      continue
    }
    const cols = [...map.keys()].sort((a, b) => a - b)
    const parts: string[] = new Array(cols.length)
    for (let i = 0; i < cols.length; i++) {
      const c = cols[i]!
      parts[i] = `${c}=${map.get(c)!.sig}`
    }
    rows[r] = {
      row: r,
      cells: map,
      sig: parts.join('\u001f'),
    }
  }

  return { workbook, sheet, date1904, rows, maxRow, maxCol }
}

/** 识别工作表表头行（跳过顶部空行和跨多列大标题行） */
function detectSheetHeaderRow(extracted: ExtractedSheet): number {
  const limit = Math.min(extracted.maxRow, 15)
  const merges = extracted.sheet?.mergeData ?? []
  let bestRow = -1
  let bestScore = -1

  for (let r = 0; r < limit; r++) {
    const row = extracted.rows[r]
    if (!row || row.cells.size === 0) continue

    const cells = [...row.cells.values()].filter((c) => !c.empty && c.alignText.length > 0)
    if (!cells.length) continue
    if (cells.length === 1) {
      const wideMerge = merges.some((m) => m.startRow <= r && m.endRow >= r && (m.endColumn - m.startColumn) >= 2)
      if (wideMerge) continue
    }
    if (cells.length < 2) continue

    let strCount = 0
    let shortCount = 0
    const distinct = new Set<string>()
    for (const c of cells) {
      distinct.add(c.alignText.toLowerCase())
      if (c.kind === 'string') strCount++
      if (c.alignText.length <= 28) shortCount++
    }
    const strRatio = strCount / cells.length
    const distinctRatio = distinct.size / cells.length
    const shortRatio = shortCount / cells.length
    const score = cells.length * 1.4 + strRatio * 6 + distinctRatio * 4 + shortRatio * 2 - r * 0.45

    if (strRatio >= 0.5 && distinctRatio >= 0.6 && score > bestScore) {
      bestScore = score
      bestRow = r
    }
  }
  return bestRow
}

/** 检测某列是否为自动递增的序号列（如 1, 2, 3, 4...），防止增删行重编号破坏对齐 */
function isSequentialIndexColumn(extracted: ExtractedSheet, col: number, startRow: number): boolean {
  let prev: number | null = null
  let total = 0
  let stepOne = 0
  let firstVal: number | null = null
  const limit = Math.min(extracted.maxRow, startRow + 200)

  for (let r = startRow; r < limit; r++) {
    const cell = extracted.rows[r]?.cells.get(col)
    if (!cell || cell.empty) continue
    let num: number | undefined
    if (cell.kind === 'number' && !cell.isDate && cell.numValue !== undefined && Number.isInteger(cell.numValue)) {
      num = cell.numValue
    } else if (cell.kind === 'string' && /^\d{1,6}$/.test(cell.alignText) && !(cell.alignText.length > 1 && cell.alignText.startsWith('0'))) {
      num = Number(cell.alignText)
    } else {
      return false
    }
    if (firstVal === null) firstVal = num
    if (prev !== null && num === prev + 1) stepOne++
    prev = num
    total++
  }

  if (total < 4 || firstVal === null || firstVal < 0 || firstVal > 1) return false
  return stepOne / (total - 1) >= 0.85
}

/** 根据表头名与列结构推导左右表的列映射关系 */
function buildColumnMapping(left: ExtractedSheet, right: ExtractedSheet): ColumnMapping {
  const leftHeaderRow = detectSheetHeaderRow(left)
  const rightHeaderRow = detectSheetHeaderRow(right)

  let rawPairs: Array<{ leftCol: number; rightCol: number }> = []
  let headerMatched = false
  let headerShifted = false

  if (leftHeaderRow >= 0 && rightHeaderRow >= 0) {
    const lCells = left.rows[leftHeaderRow]!.cells
    const rCells = right.rows[rightHeaderRow]!.cells

    const rightByName = new Map<string, number[]>()
    const rCols = [...rCells.keys()].sort((a, b) => a - b)
    let rHeaderCount = 0
    for (const c of rCols) {
      const key = rCells.get(c)!.alignText.toLowerCase()
      if (!key) continue
      rHeaderCount++
      const list = rightByName.get(key)
      if (list) list.push(c)
      else rightByName.set(key, [c])
    }

    const lCols = [...lCells.keys()].sort((a, b) => a - b)
    let lHeaderCount = 0
    const usedRight = new Set<number>()
    const matched: Array<{ leftCol: number; rightCol: number }> = []

    // 第一轮：优先精确同名且同列号匹配
    for (const lc of lCols) {
      const key = lCells.get(lc)!.alignText.toLowerCase()
      if (!key) continue
      lHeaderCount++
      const candidates = rightByName.get(key)
      if (candidates?.includes(lc) && !usedRight.has(lc)) {
        usedRight.add(lc)
        matched.push({ leftCol: lc, rightCol: lc })
      }
    }
    const matchedLeftSet = new Set(matched.map((m) => m.leftCol))
    // 第二轮：跨列同名匹配（支持插入/删除/移动列）
    for (const lc of lCols) {
      if (matchedLeftSet.has(lc)) continue
      const key = lCells.get(lc)!.alignText.toLowerCase()
      if (!key) continue
      const candidates = rightByName.get(key)
      const rc = candidates?.find((c) => !usedRight.has(c))
      if (rc !== undefined) {
        usedRight.add(rc)
        matched.push({ leftCol: lc, rightCol: rc })
      }
    }

    matched.sort((a, b) => a.leftCol - b.leftCol)
    const minHeaders = Math.min(lHeaderCount, rHeaderCount)
    if (matched.length >= Math.max(2, Math.ceil(minHeaders * 0.5)) || (minHeaders === 1 && matched.length === 1)) {
      headerMatched = true
      rawPairs = matched
      headerShifted = matched.some((p) => p.leftCol !== p.rightCol)
    }
  }

  if (!headerMatched) {
    const commonCols = Math.min(left.maxCol, right.maxCol)
    for (let c = 0; c < commonCols; c++) {
      rawPairs.push({ leftCol: c, rightCol: c })
    }
  }

  const lDataStart = headerMatched ? leftHeaderRow + 1 : 1
  const rDataStart = headerMatched ? rightHeaderRow + 1 : 1

  const pairs: ColumnPair[] = rawPairs.map((p) => ({
    leftCol: p.leftCol,
    rightCol: p.rightCol,
    isSerial: isSequentialIndexColumn(left, p.leftCol, lDataStart)
      && isSequentialIndexColumn(right, p.rightCol, rDataStart),
  }))

  // 至少保留 2 列非序号列；否则不标记任何列为序号列
  const nonSerialCount = pairs.filter((p) => !p.isSerial).length
  if (nonSerialCount < 2) {
    for (const p of pairs) p.isSerial = false
  }

  const leftToRightCol = new Map<number, number>()
  const rightToLeftCol = new Map<number, number>()
  if (headerShifted) {
    for (const p of pairs) {
      leftToRightCol.set(p.leftCol, p.rightCol)
      rightToLeftCol.set(p.rightCol, p.leftCol)
    }
  }

  return {
    alignPairs: pairs,
    headerShifted,
    leftHeaderRow: headerMatched ? leftHeaderRow : -1,
    rightHeaderRow: headerMatched ? rightHeaderRow : -1,
    leftToRightCol,
    rightToLeftCol,
  }
}

/** 按共享非序号列构造宽松行指纹（忽略新增列、序号重排和公式位移） */
function buildCoreSignatures(
  extracted: ExtractedSheet,
  pairs: ColumnPair[],
  side: 'left' | 'right',
): string[] {
  const activePairs = pairs.filter((p) => !p.isSerial)
  const usePairs = activePairs.length ? activePairs : pairs
  const sigs = new Array<string>(extracted.maxRow)

  for (let r = 0; r < extracted.maxRow; r++) {
    const row = extracted.rows[r]!
    if (row.cells.size === 0) {
      sigs[r] = ''
      continue
    }
    const parts: string[] = []
    for (let idx = 0; idx < usePairs.length; idx++) {
      const pair = usePairs[idx]!
      const col = side === 'left' ? pair.leftCol : pair.rightCol
      const cell = row.cells.get(col)
      if (!cell || cell.empty || !cell.alignText) continue
      parts.push(`${idx}=${cell.alignText}`)
    }
    if (parts.length) {
      sigs[r] = parts.join('\u001f')
    } else {
      // 该行非序号共享列全空但行内仍有内容（例如仅在 A 列填写的标题行或独占列数据）：
      // 回退到整行原始文本指纹，避免被误判为空行而与空白行/不同标题行对齐
      const fallback: string[] = []
      const cols = [...row.cells.keys()].sort((a, b) => a - b)
      for (const c of cols) {
        const cell = row.cells.get(c)!
        if (!cell.empty && cell.alignText) fallback.push(`${c}=${cell.alignText}`)
      }
      sigs[r] = fallback.length ? `RAW:${fallback.join('\u001f')}` : ''
    }
  }
  return sigs
}

/** 计算每一共享列的区分度权重（越接近唯一键权重越高，重复值多的列权重低，序号列极低） */
function computeColumnWeights(
  left: ExtractedSheet,
  right: ExtractedSheet,
  pairs: ColumnPair[],
): number[] {
  const weights = new Array<number>(pairs.length)
  const lSample = Math.min(left.maxRow, 2000)
  const rSample = Math.min(right.maxRow, 2000)

  for (let idx = 0; idx < pairs.length; idx++) {
    const pair = pairs[idx]!
    if (pair.isSerial) {
      weights[idx] = 0.2
      continue
    }
    const seen = new Set<string>()
    let nonEmpty = 0
    for (let r = 0; r < lSample; r++) {
      const val = left.rows[r]?.cells.get(pair.leftCol)?.alignText
      if (val) {
        nonEmpty++
        seen.add(val)
      }
    }
    for (let r = 0; r < rSample; r++) {
      const val = right.rows[r]?.cells.get(pair.rightCol)?.alignText
      if (val) {
        nonEmpty++
        seen.add(val)
      }
    }
    if (nonEmpty === 0) {
      weights[idx] = 0.5
      continue
    }
    // 唯一度 ∈ (0, 1] -> 权重 ∈ [0.6, 2.2]
    const distinctRatio = Math.min(1, seen.size / (nonEmpty * 0.5 + 1))
    weights[idx] = 0.6 + distinctRatio * 1.6
  }
  return weights
}

type DiffOp =
  | { type: 'equal'; left: number; right: number }
  | { type: 'delete'; left: number }
  | { type: 'insert'; right: number }

/**
 * Myers O(ND) 序列 Diff（带公共前后缀裁剪与最大编辑距离保护）。
 */
function myersDiff(left: string[], right: string[], maxD = MAX_MYERS_DISTANCE): DiffOp[] | null {
  const nTotal = left.length
  const mTotal = right.length

  let prefix = 0
  while (prefix < nTotal && prefix < mTotal && left[prefix] === right[prefix]) prefix++

  let suffix = 0
  while (
    suffix < nTotal - prefix
    && suffix < mTotal - prefix
    && left[nTotal - 1 - suffix] === right[mTotal - 1 - suffix]
  ) {
    suffix++
  }

  const n = nTotal - prefix - suffix
  const m = mTotal - prefix - suffix

  const result: DiffOp[] = []
  for (let i = 0; i < prefix; i++) result.push({ type: 'equal', left: i, right: i })

  if (n === 0 && m === 0) {
    // all equal
  } else if (n === 0) {
    for (let j = 0; j < m; j++) result.push({ type: 'insert', right: prefix + j })
  } else if (m === 0) {
    for (let i = 0; i < n; i++) result.push({ type: 'delete', left: prefix + i })
  } else {
    const limit = Math.min(maxD, n + m)
    const offset = limit
    const v = new Int32Array(2 * limit + 1)
    const trace: Int32Array[] = []
    let foundD = -1

    for (let d = 0; d <= limit; d++) {
      const snap = new Int32Array(2 * d + 1)
      for (let k = -d; k <= d; k += 2) {
        let x: number
        if (k === -d || (k !== d && v[offset + k - 1]! < v[offset + k + 1]!)) {
          x = v[offset + k + 1]!
        } else {
          x = v[offset + k - 1]! + 1
        }
        let y = x - k
        while (x < n && y < m && left[prefix + x] === right[prefix + y]) {
          x++
          y++
        }
        v[offset + k] = x
        snap[k + d] = x
        if (x >= n && y >= m) {
          foundD = d
          break
        }
      }
      trace.push(snap)
      if (foundD >= 0) break
    }

    if (foundD < 0) return null

    const midOps: DiffOp[] = []
    let x = n
    let y = m
    for (let d = foundD; d > 0; d--) {
      const prevSnap = trace[d - 1]!
      const prevD = d - 1
      const k = x - y
      const prevK = (k === -d || (k !== d && (prevSnap[k - 1 + prevD] ?? -1) < (prevSnap[k + 1 + prevD] ?? -1)))
        ? k + 1
        : k - 1
      const prevX = prevSnap[prevK + prevD]!
      const prevY = prevX - prevK

      while (x > prevX && y > prevY) {
        x--
        y--
        midOps.push({ type: 'equal', left: prefix + x, right: prefix + y })
      }
      if (x === prevX) {
        y--
        midOps.push({ type: 'insert', right: prefix + y })
      } else {
        x--
        midOps.push({ type: 'delete', left: prefix + x })
      }
    }
    while (x > 0 && y > 0) {
      x--
      y--
      midOps.push({ type: 'equal', left: prefix + x, right: prefix + y })
    }
    midOps.reverse()
    for (const op of midOps) result.push(op)
  }

  for (let i = 0; i < suffix; i++) {
    result.push({ type: 'equal', left: nTotal - suffix + i, right: mTotal - suffix + i })
  }

  return result
}

/** O(K log K) Patience LIS：从按左行号升序的候选配对中选出最长的单调保序配对子序列 */
function longestIncreasingPairs(candidates: Array<[number, number]>): Array<[number, number]> {
  const k = candidates.length
  if (k <= 1) return candidates

  const tails: number[] = [] // 存 candidates 下标
  const prev = new Int32Array(k).fill(-1)

  for (let i = 0; i < k; i++) {
    const rVal = candidates[i]![1]
    let lo = 0
    let hi = tails.length
    while (lo < hi) {
      const mid = (lo + hi) >>> 1
      if (candidates[tails[mid]!]![1] < rVal) lo = mid + 1
      else hi = mid
    }
    if (lo > 0) prev[i] = tails[lo - 1]!
    if (lo === tails.length) tails.push(i)
    else tails[lo] = i
  }

  const out: Array<[number, number]> = []
  let curr = tails[tails.length - 1] ?? -1
  while (curr >= 0) {
    out.push(candidates[curr]!)
    curr = prev[curr]!
  }
  out.reverse()
  return out
}

/** 在 [lStart, lEnd) × [rStart, rEnd) 区间查找两边各仅出现 1 次的唯一行签名并求 LIS 锚点 */
function findUniqueSigAnchors(
  leftSigs: string[],
  rightSigs: string[],
  lStart: number,
  lEnd: number,
  rStart: number,
  rEnd: number,
): Array<[number, number]> {
  const leftPos = new Map<string, number>() // -1 表示重复
  for (let l = lStart; l < lEnd; l++) {
    const s = leftSigs[l]!
    if (!s) continue
    if (leftPos.has(s)) leftPos.set(s, -1)
    else leftPos.set(s, l)
  }

  const rightPos = new Map<string, number>()
  for (let r = rStart; r < rEnd; r++) {
    const s = rightSigs[r]!
    if (!s || !leftPos.has(s) || leftPos.get(s) === -1) continue
    if (rightPos.has(s)) rightPos.set(s, -1)
    else rightPos.set(s, r)
  }

  const pairs: Array<[number, number]> = []
  for (let l = lStart; l < lEnd; l++) {
    const s = leftSigs[l]!
    if (!s) continue
    if (leftPos.get(s) !== l) continue
    const r = rightPos.get(s)
    if (r !== undefined && r >= 0) pairs.push([l, r])
  }
  return longestIncreasingPairs(pairs)
}

/** 针对大区间含重复行的场景：用 2 行连续签名（shingle）定位局部唯一块，避免退化到首行坐标比对 */
function findShingleAnchors(
  leftSigs: string[],
  rightSigs: string[],
  lStart: number,
  lEnd: number,
  rStart: number,
  rEnd: number,
): Array<[number, number]> {
  if (lEnd - lStart < 2 || rEnd - rStart < 2) return []
  const leftShingle = new Map<string, number>()
  for (let l = lStart; l < lEnd - 1; l++) {
    const a = leftSigs[l]!
    const b = leftSigs[l + 1]!
    if (!a || !b) continue
    const key = `${a}\u001e${b}`
    if (leftShingle.has(key)) leftShingle.set(key, -1)
    else leftShingle.set(key, l)
  }

  const rightShingle = new Map<string, number>()
  for (let r = rStart; r < rEnd - 1; r++) {
    const a = rightSigs[r]!
    const b = rightSigs[r + 1]!
    if (!a || !b) continue
    const key = `${a}\u001e${b}`
    if (!leftShingle.has(key) || leftShingle.get(key) === -1) continue
    if (rightShingle.has(key)) rightShingle.set(key, -1)
    else rightShingle.set(key, r)
  }

  const candidates: Array<[number, number]> = []
  for (let l = lStart; l < lEnd - 1; l++) {
    const a = leftSigs[l]!
    const b = leftSigs[l + 1]!
    if (!a || !b) continue
    const key = `${a}\u001e${b}`
    if (leftShingle.get(key) !== l) continue
    const r = rightShingle.get(key)
    if (r !== undefined && r >= 0) candidates.push([l, r])
  }
  if (!candidates.length) return []

  const lis = longestIncreasingPairs(candidates)
  // 把每对 2 行 shingle 展开为不重叠的精确锚点
  const anchors: Array<[number, number]> = []
  let lastL = lStart - 1
  let lastR = rStart - 1
  for (const [l, r] of lis) {
    for (let offset = 0; offset < 2; offset++) {
      const nl = l + offset
      const nr = r + offset
      if (nl > lastL && nr > lastR && leftSigs[nl] === rightSigs[nr]) {
        anchors.push([nl, nr])
        lastL = nl
        lastR = nr
      }
    }
  }
  return anchors
}

/** 计算两行在共享列映射下的加权相似度（0 ~ 1） */
function rowSimilarity(
  left: ExtractedRow,
  right: ExtractedRow,
  pairs: ColumnPair[],
  weights: number[],
): number {
  if (left.cells.size === 0 && right.cells.size === 0) return 1
  if (left.cells.size === 0 || right.cells.size === 0) return 0

  let matched = 0
  let total = 0

  for (let idx = 0; idx < pairs.length; idx++) {
    const pair = pairs[idx]!
    const lc = left.cells.get(pair.leftCol)
    const rc = right.cells.get(pair.rightCol)
    if ((!lc || lc.empty) && (!rc || rc.empty)) continue
    const w = weights[idx] ?? 1
    total += w
    if (!lc || !rc || lc.empty || rc.empty) continue
    if (alignCellsMatch(lc, rc)) {
      matched += w
    } else if (lc.formulaKey && rc.formulaKey && lc.formulaKey === rc.formulaKey) {
      matched += w * 0.5
    }
  }
  return total > 0 ? matched / total : 0
}

/**
 * 在无精确整行匹配的区间内，自动识别最具区分度的主键列（或双列组合键）并做 Patience LIS 锚定。
 * 解决“整表新增/修改了某列或改了数值，导致整行指纹失配而退化为首行比对”的核心痛点。
 */
function findKeyColumnAnchors(
  leftRows: ExtractedRow[],
  rightRows: ExtractedRow[],
  lStart: number,
  lEnd: number,
  rStart: number,
  rEnd: number,
  pairs: ColumnPair[],
  weights: number[],
): Array<[number, number]> {
  const n = lEnd - lStart
  const m = rEnd - rStart
  if (n < 2 || m < 2) return []

  const nonSerialIndices: number[] = []
  for (let idx = 0; idx < pairs.length; idx++) {
    if (!pairs[idx]!.isSerial) nonSerialIndices.push(idx)
  }
  if (!nonSerialIndices.length) return []

  interface KeyCandidate {
    score: number
    anchors: Array<[number, number]>
  }

  let best: KeyCandidate | null = null

  const evaluateKey = (
    leftKeyFn: (r: number) => string,
    rightKeyFn: (r: number) => string,
    bonus: number,
  ) => {
    const leftPos = new Map<string, number>()
    let lNonEmpty = 0
    for (let l = lStart; l < lEnd; l++) {
      const k = leftKeyFn(l)
      if (!k) continue
      lNonEmpty++
      if (leftPos.has(k)) leftPos.set(k, -1)
      else leftPos.set(k, l)
    }
    if (lNonEmpty < 2) return

    const rightPos = new Map<string, number>()
    let rNonEmpty = 0
    for (let r = rStart; r < rEnd; r++) {
      const k = rightKeyFn(r)
      if (!k) continue
      rNonEmpty++
      if (rightPos.has(k)) rightPos.set(k, -1)
      else rightPos.set(k, r)
    }
    if (rNonEmpty < 2) return

    const rawPairs: Array<[number, number]> = []
    let uniqueLeft = 0
    for (const [k, l] of leftPos.entries()) {
      if (l < 0) continue
      uniqueLeft++
      const r = rightPos.get(k)
      if (r !== undefined && r >= 0) rawPairs.push([l, r])
    }
    if (rawPairs.length < 2) return

    rawPairs.sort((a, b) => a[0] - b[0])
    const lis = longestIncreasingPairs(rawPairs)
    const minSide = Math.min(lNonEmpty, rNonEmpty)
    const overlapRatio = lis.length / minSide
    if (lis.length < 2 || (overlapRatio < 0.15 && lis.length < 5)) return

    // 抽样校验整行内容相似度，避免小整数或偶然碰撞列产生误锚定
    const step = Math.max(1, Math.floor(lis.length / 40))
    let simSum = 0
    let sampled = 0
    for (let i = 0; i < lis.length; i += step) {
      const [l, r] = lis[i]!
      simSum += rowSimilarity(leftRows[l]!, rightRows[r]!, pairs, weights)
      sampled++
    }
    const avgSim = sampled > 0 ? simSum / sampled : 0
    const uniqueness = uniqueLeft / lNonEmpty
    if (avgSim < 0.22 && !(uniqueness >= 0.8 && avgSim >= 0.12)) return

    const score = lis.length * (0.45 + avgSim * 1.2 + uniqueness * 0.4) * bonus
    if (!best || score > best.score) {
      best = { score, anchors: lis }
    }
  }

  // 1. 尝试单列主键（记录唯一度最高的列以便必要时构造双列组合键）
  const colStats: Array<{ idx: number; distinct: number }> = []
  for (const idx of nonSerialIndices) {
    const pair = pairs[idx]!
    const seen = new Set<string>()
    const sampleEnd = Math.min(lEnd, lStart + 500)
    for (let l = lStart; l < sampleEnd; l++) {
      const val = leftRows[l]!.cells.get(pair.leftCol)?.alignText
      if (val) seen.add(val)
    }
    colStats.push({ idx, distinct: seen.size })
    if (seen.size >= 2) {
      evaluateKey(
        (l) => leftRows[l]!.cells.get(pair.leftCol)?.alignText ?? '',
        (r) => rightRows[r]!.cells.get(pair.rightCol)?.alignText ?? '',
        1.0,
      )
    }
  }

  // 2. 若单列锚定覆盖率不足 60%，尝试前 3 个高基数列的两两组合键（如 客户+日期、商品+规格）
  const bestCovered = best ? (best as KeyCandidate).anchors.length / Math.min(n, m) : 0
  if (bestCovered < 0.6 && colStats.length >= 2) {
    colStats.sort((a, b) => b.distinct - a.distinct)
    const top = colStats.slice(0, 3).map((s) => s.idx)
    for (let a = 0; a < top.length; a++) {
      for (let b = a + 1; b < top.length; b++) {
        const p1 = pairs[top[a]!]!
        const p2 = pairs[top[b]!]!
        evaluateKey(
          (l) => {
            const v1 = leftRows[l]!.cells.get(p1.leftCol)?.alignText ?? ''
            const v2 = leftRows[l]!.cells.get(p2.leftCol)?.alignText ?? ''
            return v1 && v2 ? `${v1}\u001f${v2}` : ''
          },
          (r) => {
            const v1 = rightRows[r]!.cells.get(p1.rightCol)?.alignText ?? ''
            const v2 = rightRows[r]!.cells.get(p2.rightCol)?.alignText ?? ''
            return v1 && v2 ? `${v1}\u001f${v2}` : ''
          },
          0.95,
        )
      }
    }
  }

  return best ? (best as KeyCandidate).anchors : []
}

interface RawAlignedRow {
  kind: 'same' | 'modified' | 'added' | 'deleted'
  leftRow: number | null
  rightRow: number | null
}

/** 将同一变更块内的 delete 行和 insert 行做单调加权相似度配对，识别“修改行” */
function pairChangeHunk(
  delIndices: number[],
  insIndices: number[],
  leftRows: ExtractedRow[],
  rightRows: ExtractedRow[],
  pairs: ColumnPair[],
  weights: number[],
): RawAlignedRow[] {
  if (!delIndices.length) return insIndices.map((r) => ({ kind: 'added', leftRow: null, rightRow: r }))
  if (!insIndices.length) return delIndices.map((l) => ({ kind: 'deleted', leftRow: l, rightRow: null }))

  if (delIndices.length === 1 && insIndices.length === 1) {
    const l = delIndices[0]!
    const r = insIndices[0]!
    const lr = leftRows[l]!
    const rr = rightRows[r]!
    if (lr.cells.size > 0 && rr.cells.size > 0) {
      const sim = rowSimilarity(lr, rr, pairs, weights)
      // 单列修改或至少共享部分单元格时配成修改行；多列且完全无交集时拆分为删+增更清晰
      if (sim >= 0.15 || (lr.cells.size <= 1 && rr.cells.size <= 1)) {
        return [{ kind: 'modified', leftRow: l, rightRow: r }]
      }
      return [
        { kind: 'deleted', leftRow: l, rightRow: null },
        { kind: 'added', leftRow: null, rightRow: r },
      ]
    }
  }

  const L = delIndices.length
  const R = insIndices.length
  const matchedPairs: Array<[number, number]> = []

  if (L * R <= MAX_DP_PAIR_PRODUCT) {
    const THRESHOLD = 0.32
    const scores = new Float64Array(L * R)
    for (let i = 0; i < L; i++) {
      const lr = leftRows[delIndices[i]!]!
      for (let j = 0; j < R; j++) {
        scores[i * R + j] = rowSimilarity(lr, rightRows[insIndices[j]!]!, pairs, weights)
      }
    }
    const cols = R + 1
    const dp = new Float64Array((L + 1) * cols)
    const dir = new Uint8Array((L + 1) * cols) // 1 = skip L, 2 = skip R, 3 = match

    for (let i = 1; i <= L; i++) {
      for (let j = 1; j <= R; j++) {
        let best = dp[(i - 1) * cols + j]!
        let d = 1
        const skipR = dp[i * cols + (j - 1)]!
        if (skipR > best) {
          best = skipR
          d = 2
        }
        const sim = scores[(i - 1) * R + (j - 1)]!
        if (sim >= THRESHOLD) {
          const take = dp[(i - 1) * cols + (j - 1)]! + sim + 0.001
          if (take > best) {
            best = take
            d = 3
          }
        }
        dp[i * cols + j] = best
        dir[i * cols + j] = d
      }
    }

    let i = L
    let j = R
    while (i > 0 && j > 0) {
      const d = dir[i * cols + j]
      if (d === 3) {
        matchedPairs.push([i - 1, j - 1])
        i--
        j--
      } else if (d === 1) {
        i--
      } else {
        j--
      }
    }
    matchedPairs.reverse()
  } else {
    // 超大块降级：选取区分度最高的非序号列做单调匹配（不再盲目使用可能是序号的第 1 列）
    let bestColIdx = -1
    let bestWeight = -1
    for (let idx = 0; idx < pairs.length; idx++) {
      if (pairs[idx]!.isSerial) continue
      const w = weights[idx] ?? 1
      if (w > bestWeight) {
        bestWeight = w
        bestColIdx = idx
      }
    }
    if (bestColIdx >= 0) {
      const pair = pairs[bestColIdx]!
      const rightByKey = new Map<string, number[]>()
      for (let j = 0; j < R; j++) {
        const key = rightRows[insIndices[j]!]!.cells.get(pair.rightCol)?.alignText
        if (!key) continue
        const list = rightByKey.get(key)
        if (list) list.push(j)
        else rightByKey.set(key, [j])
      }
      let lastRight = -1
      for (let i = 0; i < L; i++) {
        const lr = leftRows[delIndices[i]!]!
        const key = lr.cells.get(pair.leftCol)?.alignText
        if (!key) continue
        const list = rightByKey.get(key)
        if (!list) continue
        const found = list.find((idx) => idx > lastRight && rowSimilarity(lr, rightRows[insIndices[idx]!]!, pairs, weights) >= 0.3)
        if (found !== undefined) {
          matchedPairs.push([i, found])
          lastRight = found
        }
      }
    }
  }

  const out: RawAlignedRow[] = []
  let prevI = 0
  let prevJ = 0
  for (const [pi, pj] of matchedPairs) {
    for (let i = prevI; i < pi; i++) out.push({ kind: 'deleted', leftRow: delIndices[i]!, rightRow: null })
    for (let j = prevJ; j < pj; j++) out.push({ kind: 'added', leftRow: null, rightRow: insIndices[j]! })
    out.push({ kind: 'modified', leftRow: delIndices[pi]!, rightRow: insIndices[pj]! })
    prevI = pi + 1
    prevJ = pj + 1
  }
  for (let i = prevI; i < L; i++) out.push({ kind: 'deleted', leftRow: delIndices[i]!, rightRow: null })
  for (let j = prevJ; j < R; j++) out.push({ kind: 'added', leftRow: null, rightRow: insIndices[j]! })
  return out
}

/** 精确判断配对后的左右两行在所有列上是否完全无差异 */
function isPairedRowIdentical(
  leftRow: ExtractedRow | undefined,
  rightRow: ExtractedRow | undefined,
  mapping: ColumnMapping,
): boolean {
  if (!mapping.headerShifted) {
    return (leftRow?.sig ?? '') === (rightRow?.sig ?? '')
  }
  const lCells = leftRow?.cells
  const rCells = rightRow?.cells
  const visitedRight = new Set<number>()

  if (lCells) {
    for (const [lc, lCell] of lCells.entries()) {
      const rc = mapping.leftToRightCol.get(lc)
      if (rc === undefined) return false
      visitedRight.add(rc)
      const rCell = rCells?.get(rc) ?? EMPTY_NORM
      if (compareNormalizedCells(lCell, rCell) !== null) return false
    }
  }
  if (rCells) {
    for (const [rc, rCell] of rCells.entries()) {
      if (visitedRight.has(rc)) continue
      const lc = mapping.rightToLeftCol.get(rc)
      if (lc === undefined) return false
      const lCell = lCells?.get(lc) ?? EMPTY_NORM
      if (compareNormalizedCells(lCell, rCell) !== null) return false
    }
  }
  return true
}

function alignRows(
  left: ExtractedSheet,
  right: ExtractedSheet,
  requestedMode: AlignMode,
  notices: string[],
  mapping: ColumnMapping,
): { rows: RawAlignedRow[]; effectiveMode: AlignMode } {
  if (!left.sheet && right.sheet) {
    return {
      rows: right.rows.map((r) => ({ kind: 'added', leftRow: null, rightRow: r.row })),
      effectiveMode: requestedMode,
    }
  }
  if (left.sheet && !right.sheet) {
    return {
      rows: left.rows.map((l) => ({ kind: 'deleted', leftRow: l.row, rightRow: null })),
      effectiveMode: requestedMode,
    }
  }

  const maxRow = Math.max(left.maxRow, right.maxRow)
  if (requestedMode === 'coordinate') {
    return { rows: coordinateAlign(left, right, maxRow), effectiveMode: 'coordinate' }
  }

  if (left.maxRow > MAX_SMART_ROWS || right.maxRow > MAX_SMART_ROWS) {
    notices.push(`当前工作表超过 ${MAX_SMART_ROWS.toLocaleString()} 行，已自动切换为「按坐标对齐」以保持流畅。`)
    return { rows: coordinateAlign(left, right, maxRow), effectiveMode: 'coordinate' }
  }

  const leftCore = buildCoreSignatures(left, mapping.alignPairs, 'left')
  const rightCore = buildCoreSignatures(right, mapping.alignPairs, 'right')
  const colWeights = computeColumnWeights(left, right, mapping.alignPairs)

  const aligned: RawAlignedRow[] = []

  const emitPair = (l: number, r: number) => {
    const identical = isPairedRowIdentical(left.rows[l], right.rows[r], mapping)
    aligned.push({ kind: identical ? 'same' : 'modified', leftRow: l, rightRow: r })
  }

  const alignHunk = (delIndices: number[], insIndices: number[], depth: number) => {
    if (!delIndices.length) {
      for (const r of insIndices) aligned.push({ kind: 'added', leftRow: null, rightRow: r })
      return
    }
    if (!insIndices.length) {
      for (const l of delIndices) aligned.push({ kind: 'deleted', leftRow: l, rightRow: null })
      return
    }
    // 对连续索引块先尝试自动主键列锚定（解决全表数值/状态改动时准确对齐每条记录）
    const isContiguous =
      delIndices[delIndices.length - 1]! - delIndices[0]! === delIndices.length - 1
      && insIndices[insIndices.length - 1]! - insIndices[0]! === insIndices.length - 1

    if (isContiguous && depth < 6 && delIndices.length >= 2 && insIndices.length >= 2) {
      const lStart = delIndices[0]!
      const lEnd = lStart + delIndices.length
      const rStart = insIndices[0]!
      const rEnd = rStart + insIndices.length
      const keyAnchors = findKeyColumnAnchors(
        left.rows, right.rows, lStart, lEnd, rStart, rEnd, mapping.alignPairs, colWeights,
      )
      if (keyAnchors.length) {
        let curL = lStart
        let curR = rStart
        for (const [al, ar] of keyAnchors) {
          if (al > curL || ar > curR) {
            alignSegment(curL, al, curR, ar, depth + 1, false)
          }
          emitPair(al, ar)
          curL = al + 1
          curR = ar + 1
        }
        if (curL < lEnd || curR < rEnd) {
          alignSegment(curL, lEnd, curR, rEnd, depth + 1, false)
        }
        return
      }
    }

    const paired = pairChangeHunk(delIndices, insIndices, left.rows, right.rows, mapping.alignPairs, colWeights)
    for (const row of paired) {
      if (row.leftRow !== null && row.rightRow !== null) {
        emitPair(row.leftRow, row.rightRow)
      } else {
        aligned.push(row)
      }
    }
  }

  const alignSegment = (
    lStart: number,
    lEnd: number,
    rStart: number,
    rEnd: number,
    depth: number,
    allowHeaderAnchor: boolean,
  ) => {
    // 1. 裁剪两端精确相同的前后缀（使用共享核心签名）
    let ls = lStart
    let rs = rStart
    let le = lEnd
    let re = rEnd

    const prefixPairs: Array<[number, number]> = []
    while (ls < le && rs < re && leftCore[ls] === rightCore[rs]) {
      // 跳过空行被错误吞进前导标题区：仅当非空或两头都在同位时直接配对
      prefixPairs.push([ls, rs])
      ls++
      rs++
    }
    const suffixPairs: Array<[number, number]> = []
    while (ls < le && rs < re && leftCore[le - 1] === rightCore[re - 1]) {
      le--
      re--
      suffixPairs.push([le, re])
    }
    suffixPairs.reverse()

    for (const [l, r] of prefixPairs) emitPair(l, r)

    const n = le - ls
    const m = re - rs

    if (n === 0 && m === 0) {
      // done
    } else if (n === 0) {
      for (let r = rs; r < re; r++) aligned.push({ kind: 'added', leftRow: null, rightRow: r })
    } else if (m === 0) {
      for (let l = ls; l < le; l++) aligned.push({ kind: 'deleted', leftRow: l, rightRow: null })
    } else if (
      allowHeaderAnchor
      && mapping.leftHeaderRow >= ls && mapping.leftHeaderRow < le
      && mapping.rightHeaderRow >= rs && mapping.rightHeaderRow < re
    ) {
      // 2. 优先锚定检测到的表头行（解决一侧顶部新增标题/说明行导致整张表错位）
      const lh = mapping.leftHeaderRow
      const rh = mapping.rightHeaderRow
      if (lh > ls || rh > rs) alignSegment(ls, lh, rs, rh, depth + 1, false)
      emitPair(lh, rh)
      if (lh + 1 < le || rh + 1 < re) alignSegment(lh + 1, le, rh + 1, re, depth + 1, false)
    } else {
      // 3. Stage A：唯一核心签名 Patience LIS（O(N log N)，无编辑距离上限，任意位置重合都能精准锁定）
      const uniqueAnchors = depth < 12 ? findUniqueSigAnchors(leftCore, rightCore, ls, le, rs, re) : []
      if (uniqueAnchors.length) {
        let curL = ls
        let curR = rs
        for (const [al, ar] of uniqueAnchors) {
          if (al > curL || ar > curR) alignSegment(curL, al, curR, ar, depth + 1, false)
          emitPair(al, ar)
          curL = al + 1
          curR = ar + 1
        }
        if (curL < le || curR < re) alignSegment(curL, le, curR, re, depth + 1, false)
      } else {
        // 4. Stage B：大区间重复行 2-行 Shingle 块锚定
        const shingleAnchors = (depth < 8 && n + m > MAX_MYERS_DISTANCE)
          ? findShingleAnchors(leftCore, rightCore, ls, le, rs, re)
          : []
        if (shingleAnchors.length) {
          let curL = ls
          let curR = rs
          for (const [al, ar] of shingleAnchors) {
            if (al > curL || ar > curR) alignSegment(curL, al, curR, ar, depth + 1, false)
            emitPair(al, ar)
            curL = al + 1
            curR = ar + 1
          }
          if (curL < le || curR < re) alignSegment(curL, le, curR, re, depth + 1, false)
        } else {
          // 5. Stage C：Myers Diff 匹配剩余重复精确行
          const ops = (n + m <= MAX_MYERS_DISTANCE * 2)
            ? myersDiff(leftCore.slice(ls, le), rightCore.slice(rs, re), MAX_MYERS_DISTANCE)
            : null
          const hasEqual = ops?.some((op) => op.type === 'equal') ?? false

          if (ops && hasEqual) {
            let delBuf: number[] = []
            let insBuf: number[] = []
            const flushBuf = () => {
              if (!delBuf.length && !insBuf.length) return
              alignHunk(delBuf, insBuf, depth + 1)
              delBuf = []
              insBuf = []
            }
            for (const op of ops) {
              if (op.type === 'equal') {
                flushBuf()
                emitPair(ls + op.left, rs + op.right)
              } else if (op.type === 'delete') {
                delBuf.push(ls + op.left)
              } else {
                insBuf.push(rs + op.right)
              }
            }
            flushBuf()
          } else {
            // 6. Stage D & E：自动主键列锚定 + 加权相似度 DP
            const delIndices = Array.from({ length: n }, (_, i) => ls + i)
            const insIndices = Array.from({ length: m }, (_, i) => rs + i)
            alignHunk(delIndices, insIndices, depth + 1)
          }
        }
      }
    }

    for (const [l, r] of suffixPairs) emitPair(l, r)
  }

  alignSegment(0, left.maxRow, 0, right.maxRow, 0, true)

  // 尾部纯新增/纯删除（如空白模板在末尾填满数据）：若对侧超出有效数据区且未发生行号错位，
  // 直接对应原行号以保留空白模板的原始网格线与合并单元格，避免用灰色占位行覆盖。
  for (let i = aligned.length - 1; i >= 0; i--) {
    const row = aligned[i]!
    if (row.kind === 'added' && row.leftRow === null && row.rightRow !== null && row.rightRow >= left.maxRow && i === row.rightRow) {
      row.leftRow = row.rightRow
    } else if (row.kind === 'deleted' && row.rightRow === null && row.leftRow !== null && row.leftRow >= right.maxRow && i === row.leftRow) {
      row.rightRow = row.leftRow
    } else {
      break
    }
  }

  return { rows: aligned, effectiveMode: 'smart' }
}

function coordinateAlign(left: ExtractedSheet, right: ExtractedSheet, maxRow: number): RawAlignedRow[] {
  const aligned: RawAlignedRow[] = []
  for (let r = 0; r < maxRow; r++) {
    const lr = left.rows[r]
    const rr = right.rows[r]
    const lEmpty = !lr || lr.cells.size === 0
    const rEmpty = !rr || rr.cells.size === 0
    if (lEmpty && rEmpty) {
      aligned.push({ kind: 'same', leftRow: r, rightRow: r })
    } else if (lEmpty && !rEmpty) {
      aligned.push({ kind: 'added', leftRow: r, rightRow: r })
    } else if (!lEmpty && rEmpty) {
      aligned.push({ kind: 'deleted', leftRow: r, rightRow: r })
    } else if (lr!.sig === rr!.sig) {
      aligned.push({ kind: 'same', leftRow: r, rightRow: r })
    } else {
      aligned.push({ kind: 'modified', leftRow: r, rightRow: r })
    }
  }
  return aligned
}

/** 按过滤模式（all / diff / same）构建展示行，在被折叠区间插入 fold 行 */
function buildDisplayRows(aligned: RawAlignedRow[], rowFilter: RowFilterMode, headerRowIdx = 0): AlignedRowMeta[] {
  if (rowFilter === 'all') {
    return aligned.map((row) => ({ leftRow: row.leftRow, rightRow: row.rightRow, kind: row.kind }))
  }

  if (rowFilter === 'same') {
    const keep = new Uint8Array(aligned.length)
    let hasSame = false
    for (let i = 0; i < aligned.length; i++) {
      if (aligned[i]!.kind === 'same') {
        keep[i] = 1
        hasSame = true
      }
    }
    if (hasSame && headerRowIdx >= 0 && headerRowIdx < aligned.length) {
      keep[headerRowIdx] = 1
    }

    const out: AlignedRowMeta[] = []
    let i = 0
    while (i < aligned.length) {
      if (keep[i]) {
        const row = aligned[i]!
        out.push({ leftRow: row.leftRow, rightRow: row.rightRow, kind: row.kind })
        i++
      } else {
        let count = 0
        while (i < aligned.length && !keep[i]) {
          count++
          i++
        }
        out.push({ leftRow: null, rightRow: null, kind: 'fold', foldKind: 'diff', omittedCount: count })
      }
    }
    return out
  }

  const hasAnyDiff = aligned.some((r) => r.kind !== 'same')
  if (!hasAnyDiff) {
    return aligned.slice(0, Math.min(aligned.length, 30)).map((r) => ({ leftRow: r.leftRow, rightRow: r.rightRow, kind: r.kind }))
  }

  const keep = new Uint8Array(aligned.length)
  if (aligned.length > 0) keep[0] = 1
  if (headerRowIdx > 0 && headerRowIdx < aligned.length) keep[headerRowIdx] = 1

  for (let i = 0; i < aligned.length; i++) {
    if (aligned[i]!.kind !== 'same') {
      const start = Math.max(0, i - CONTEXT_ROWS)
      const end = Math.min(aligned.length - 1, i + CONTEXT_ROWS)
      for (let k = start; k <= end; k++) keep[k] = 1
    }
  }

  for (let i = 1; i < aligned.length - 1; i++) {
    if (!keep[i] && keep[i - 1] && keep[i + 1]) keep[i] = 1
  }

  const out: AlignedRowMeta[] = []
  let i = 0
  while (i < aligned.length) {
    if (keep[i]) {
      const row = aligned[i]!
      out.push({ leftRow: row.leftRow, rightRow: row.rightRow, kind: row.kind })
      i++
    } else {
      let count = 0
      while (i < aligned.length && !keep[i]) {
        count++
        i++
      }
      out.push({ leftRow: null, rightRow: null, kind: 'fold', foldKind: 'same', omittedCount: count })
    }
  }
  return out
}

const EMPTY_NORM: NormalizedCell = { empty: true, kind: 'empty', isDate: false, sig: '', alignText: '', displayText: '' }

// ---- Diff 视觉调色板（高可读、柔和克制） ----
const DIFF_PALETTE: Record<DiffKind, { bg: string; fg: string; border: string; rowBg: string }> = {
  added: { bg: '#DCFCE7', fg: '#14532D', border: '#22C55E', rowBg: '#F0FDF4' },
  deleted: { bg: '#FEE2E2', fg: '#7F1D1D', border: '#EF4444', rowBg: '#FEF2F2' },
  modified: { bg: '#FEF3C7', fg: '#78350F', border: '#F59E0B', rowBg: '#FFFBEB' },
  formula: { bg: '#DBEAFE', fg: '#1E3A8A', border: '#3B82F6', rowBg: '#EFF6FF' },
}

const PLACEHOLDER_BG = '#F3F4F6'
const FOLD_STYLE: IStyleData = {
  bg: { rgb: '#F8FAFC' },
  cl: { rgb: '#64748B' },
  it: 1,
  fs: 10,
  ht: 1,
  vt: 2,
}

function makeDiffBorder(rgb: string): IBorderData {
  const edge = { s: 8 as const, cl: { rgb } }
  return { t: edge, b: edge, l: edge, r: edge }
}

function createStylePool(styles: Record<string, IStyleData>) {
  const byKey = new Map<string, string>()
  return function intern(style: IStyleData | undefined): string | undefined {
    if (!style || !Object.keys(style).length) return undefined
    const key = JSON.stringify(style)
    let id = byKey.get(key)
    if (!id) {
      id = `d${byKey.size}`
      byKey.set(key, id)
      styles[id] = style
    }
    return id
  }
}

function stripToCleanStyle(base: IStyleData | undefined): IStyleData {
  if (!base) return {}
  const clean: IStyleData = {}
  if (base.ff) clean.ff = base.ff
  if (base.fs) clean.fs = base.fs
  if (base.bl !== undefined) clean.bl = base.bl
  if (base.it !== undefined) clean.it = base.it
  if (base.ht !== undefined) clean.ht = base.ht
  if (base.vt !== undefined) clean.vt = base.vt
  if (base.tb !== undefined) clean.tb = base.tb
  if (base.n) clean.n = base.n
  if (base.pd) clean.pd = base.pd
  return clean
}

function composeCellStyle(
  base: IStyleData | undefined,
  highlight: DiffKind | 'row-added' | 'row-deleted' | 'placeholder' | null,
  preserveStyles: boolean,
  showFormulaText: boolean,
): IStyleData {
  const result: IStyleData = preserveStyles ? (base ? { ...base } : {}) : stripToCleanStyle(base)
  if (showFormulaText) delete result.n

  if (highlight === 'placeholder') {
    result.bg = { rgb: PLACEHOLDER_BG }
    return result
  }
  if (highlight === 'row-added') {
    if (!preserveStyles || !result.bg) result.bg = { rgb: DIFF_PALETTE.added.rowBg }
    return result
  }
  if (highlight === 'row-deleted') {
    if (!preserveStyles || !result.bg) result.bg = { rgb: DIFF_PALETTE.deleted.rowBg }
    return result
  }
  if (highlight) {
    const tone = DIFF_PALETTE[highlight]
    if (preserveStyles) {
      if (!result.bg) result.bg = { rgb: tone.bg }
      result.bd = makeDiffBorder(tone.border)
      if (highlight === 'deleted') result.st = { s: 1 }
    } else {
      result.bg = { rgb: tone.bg }
      result.cl = { rgb: tone.fg }
      if (highlight === 'deleted') result.st = { s: 1 }
    }
  }
  return result
}

function remapMerges(
  merges: IRange[] | undefined,
  origToDisplay: Map<number, number>,
  isIdentity: boolean,
): { merges: IRange[]; dropped: number } {
  if (!merges?.length) return { merges: [], dropped: 0 }
  if (isIdentity) return { merges: merges.map((m) => ({ ...m })), dropped: 0 }

  const out: IRange[] = []
  let dropped = 0
  for (const range of merges) {
    const start = origToDisplay.get(range.startRow)
    const end = origToDisplay.get(range.endRow)
    if (start === undefined || end === undefined) {
      dropped++
      continue
    }
    const expectedSpan = range.endRow - range.startRow
    if (end - start !== expectedSpan) {
      dropped++
      continue
    }
    let contiguous = true
    for (let r = range.startRow; r <= range.endRow; r++) {
      if (origToDisplay.get(r) !== start + (r - range.startRow)) {
        contiguous = false
        break
      }
    }
    if (contiguous) {
      out.push({ startRow: start, endRow: end, startColumn: range.startColumn, endColumn: range.endColumn })
    } else {
      dropped++
    }
  }
  return { merges: out, dropped }
}

function buildAddressLabel(
  leftColLabel: string | null,
  rightColLabel: string | null,
  leftRow: number | null,
  rightRow: number | null,
): string {
  if (leftRow !== null && rightRow !== null && leftColLabel && rightColLabel) {
    const leftAddr = `${leftColLabel}${leftRow + 1}`
    const rightAddr = `${rightColLabel}${rightRow + 1}`
    return leftAddr === rightAddr ? leftAddr : `${leftAddr} → ${rightAddr}`
  }
  if (rightRow !== null && rightColLabel) return `+ ${rightColLabel}${rightRow + 1}`
  if (leftRow !== null && leftColLabel) return `- ${leftColLabel}${leftRow + 1}`
  return leftColLabel ?? rightColLabel ?? ''
}

interface RowCellComparison {
  leftCol: number | null
  rightCol: number | null
  leftCell: NormalizedCell
  rightCell: NormalizedCell
  kind: DiffKind
}

function compareRowCells(
  lr: ExtractedRow | undefined,
  rr: ExtractedRow | undefined,
  mapping: ColumnMapping,
  useColumnMapping: boolean,
): RowCellComparison[] {
  const out: RowCellComparison[] = []

  if (!useColumnMapping || !mapping.headerShifted || !lr || !rr) {
    const cols = new Set<number>()
    if (lr) for (const c of lr.cells.keys()) cols.add(c)
    if (rr) for (const c of rr.cells.keys()) cols.add(c)
    const sortedCols = [...cols].sort((a, b) => a - b)

    for (const col of sortedCols) {
      const lc = lr?.cells.get(col) ?? EMPTY_NORM
      const rc = rr?.cells.get(col) ?? EMPTY_NORM
      const kind = compareNormalizedCells(lc, rc)
      if (!kind) continue
      out.push({ leftCol: col, rightCol: col, leftCell: lc, rightCell: rc, kind })
    }
    return out
  }

  // 列发生位移/增删时：按同名表头列映射比对，未映射列分别标为删/增
  const visitedRight = new Set<number>()
  const lCols = [...lr.cells.keys()].sort((a, b) => a - b)

  for (const lc of lCols) {
    const lCell = lr.cells.get(lc)!
    const rc = mapping.leftToRightCol.get(lc)
    if (rc !== undefined) {
      visitedRight.add(rc)
      const rCell = rr.cells.get(rc) ?? EMPTY_NORM
      const kind = compareNormalizedCells(lCell, rCell)
      if (kind) out.push({ leftCol: lc, rightCol: rc, leftCell: lCell, rightCell: rCell, kind })
    } else if (!lCell.empty) {
      out.push({ leftCol: lc, rightCol: null, leftCell: lCell, rightCell: EMPTY_NORM, kind: 'deleted' })
    }
  }

  const rCols = [...rr.cells.keys()].sort((a, b) => a - b)
  for (const rc of rCols) {
    if (visitedRight.has(rc)) continue
    const rCell = rr.cells.get(rc)!
    const lc = mapping.rightToLeftCol.get(rc)
    if (lc !== undefined) {
      const lCell = lr.cells.get(lc) ?? EMPTY_NORM
      const kind = compareNormalizedCells(lCell, rCell)
      if (kind) out.push({ leftCol: lc, rightCol: rc, leftCell: lCell, rightCell: rCell, kind })
    } else if (!rCell.empty) {
      out.push({ leftCol: null, rightCol: rc, leftCell: EMPTY_NORM, rightCell: rCell, kind: 'added' })
    }
  }

  return out
}

/** 轻量摘要计算（供后台给所有 Sheet 标签算差异角标，不构建完整 Univer 快照） */
export function computeSheetDiffSummary(
  leftWorkbook: IWorkbookData | null,
  rightWorkbook: IWorkbookData | null,
  alignMode: AlignMode = 'smart',
): SheetDiffStats {
  const left = extractSheet(leftWorkbook)
  const right = extractSheet(rightWorkbook)
  const notices: string[] = []
  const mapping = buildColumnMapping(left, right)
  const { rows: aligned, effectiveMode } = alignRows(left, right, alignMode, notices, mapping)
  const useColMap = effectiveMode === 'smart' && mapping.headerShifted

  const stats: SheetDiffStats = {
    total: 0,
    added: 0,
    deleted: 0,
    modified: 0,
    formula: 0,
    addedRows: 0,
    deletedRows: 0,
    modifiedRows: 0,
    sameRows: 0,
  }

  for (const row of aligned) {
    const lr = row.leftRow !== null ? left.rows[row.leftRow] : undefined
    const rr = row.rightRow !== null ? right.rows[row.rightRow] : undefined
    if (row.kind === 'same') {
      if ((lr?.cells.size ?? 0) > 0 || (rr?.cells.size ?? 0) > 0) stats.sameRows++
      continue
    }
    if (row.kind === 'added') stats.addedRows++
    else if (row.kind === 'deleted') stats.deletedRows++
    else if (row.kind === 'modified') stats.modifiedRows++

    for (const cmp of compareRowCells(lr, rr, mapping, useColMap)) {
      stats.total++
      stats[cmp.kind]++
    }
  }

  return stats
}

/**
 * 核心比对函数：将左右单表 Univer 快照进行智能行/列对齐、差异分析、着色与统一尺寸，
 * 输出可直接交给左右两个只读 Univer 实例同步渲染的结果。
 */
export function diffSheetSnapshots(
  leftWorkbook: IWorkbookData | null,
  rightWorkbook: IWorkbookData | null,
  options: DiffOptions,
  sheetTitle = 'Sheet1',
): SheetDiffResult {
  const left = extractSheet(leftWorkbook)
  const right = extractSheet(rightWorkbook)
  const notices: string[] = []

  const mapping = buildColumnMapping(left, right)
  const { rows: aligned, effectiveMode } = alignRows(left, right, options.alignMode, notices, mapping)
  const useColMap = effectiveMode === 'smart' && mapping.headerShifted

  if (useColMap) {
    notices.push('检测到表头列存在增删或位置调整，已按列名自动匹配对应列进行比对。')
  }

  const headerAlignedIdx = mapping.leftHeaderRow >= 0
    ? aligned.findIndex((r) => r.leftRow === mapping.leftHeaderRow)
    : 0
  const rowFilter: RowFilterMode = options.rowFilter ?? (options.onlyDiffRows ? 'diff' : 'all')
  const isFoldedMode = rowFilter !== 'all'
  const displayRows = buildDisplayRows(aligned, rowFilter, Math.max(0, headerAlignedIdx))

  // 基于全量对齐行计算准确统计（即使切换到「仅看差异」或「仅看相同」，统计数字仍保持全表真实值）
  const stats: SheetDiffStats = {
    total: 0,
    added: 0,
    deleted: 0,
    modified: 0,
    formula: 0,
    addedRows: 0,
    deletedRows: 0,
    modifiedRows: 0,
    sameRows: 0,
  }

  for (const row of aligned) {
    const lr = row.leftRow !== null ? left.rows[row.leftRow] : undefined
    const rr = row.rightRow !== null ? right.rows[row.rightRow] : undefined
    if (row.kind === 'same') {
      if ((lr?.cells.size ?? 0) > 0 || (rr?.cells.size ?? 0) > 0) stats.sameRows++
      continue
    }
    if (row.kind === 'added') stats.addedRows++
    else if (row.kind === 'deleted') stats.deletedRows++
    else if (row.kind === 'modified') stats.modifiedRows++

    for (const cmp of compareRowCells(lr, rr, mapping, useColMap)) {
      stats.total++
      stats[cmp.kind]++
    }
  }

  if (rowFilter === 'same' && stats.sameRows === 0) {
    notices.push('当前工作表没有完全相同的行。')
  }

  const diffs: CellDiffEntry[] = []
  const cellDiffMap: Record<string, CellDiffEntry> = {}

  const leftRowCellDiffs = new Map<number, Map<number, DiffKind>>()
  const rightRowCellDiffs = new Map<number, Map<number, DiffKind>>()

  const leftOrigToDisplay = new Map<number, number>()
  const rightOrigToDisplay = new Map<number, number>()
  for (let dRow = 0; dRow < displayRows.length; dRow++) {
    const meta = displayRows[dRow]!
    if (meta.leftRow !== null) leftOrigToDisplay.set(meta.leftRow, dRow)
    if (meta.rightRow !== null) rightOrigToDisplay.set(meta.rightRow, dRow)
  }

  for (let dRow = 0; dRow < displayRows.length; dRow++) {
    const meta = displayRows[dRow]!
    if (meta.kind === 'fold' || meta.kind === 'same') continue

    const lr = meta.leftRow !== null ? left.rows[meta.leftRow] : undefined
    const rr = meta.rightRow !== null ? right.rows[meta.rightRow] : undefined
    const comparisons = compareRowCells(lr, rr, mapping, useColMap)

    let lDiffMap: Map<number, DiffKind> | undefined
    let rDiffMap: Map<number, DiffKind> | undefined

    for (const cmp of comparisons) {

      if (cmp.leftCol !== null) {
        if (!lDiffMap) {
          lDiffMap = new Map()
          leftRowCellDiffs.set(dRow, lDiffMap)
        }
        lDiffMap.set(cmp.leftCol, cmp.kind)
      }
      if (cmp.rightCol !== null) {
        if (!rDiffMap) {
          rDiffMap = new Map()
          rightRowCellDiffs.set(dRow, rDiffMap)
        }
        rDiffMap.set(cmp.rightCol, cmp.kind)
      }

      if (diffs.length < MAX_DIFF_ENTRIES) {
        const primaryCol = cmp.rightCol ?? cmp.leftCol ?? 0
        const leftLbl = cmp.leftCol !== null ? columnLabel(cmp.leftCol) : null
        const rightLbl = cmp.rightCol !== null ? columnLabel(cmp.rightCol) : null
        const entry: CellDiffEntry = {
          id: `${dRow}:${cmp.leftCol ?? ''}:${cmp.rightCol ?? ''}`,
          kind: cmp.kind,
          displayRow: dRow,
          col: primaryCol,
          leftCol: cmp.leftCol,
          rightCol: cmp.rightCol,
          leftRow: meta.leftRow,
          rightRow: meta.rightRow,
          colLabel: rightLbl ?? leftLbl ?? columnLabel(primaryCol),
          addressLabel: buildAddressLabel(leftLbl, rightLbl, meta.leftRow, meta.rightRow),
          beforeValue: cmp.leftCell.displayText,
          afterValue: cmp.rightCell.displayText,
          beforeFormula: cmp.leftCell.formula,
          afterFormula: cmp.rightCell.formula,
          rowKind: meta.kind,
        }
        diffs.push(entry)
        if (cmp.leftCol !== null) {
          cellDiffMap[`L:${dRow}:${cmp.leftCol}`] = entry
          cellDiffMap[`${dRow}:${cmp.leftCol}`] = entry
        }
        if (cmp.rightCol !== null) {
          cellDiffMap[`R:${dRow}:${cmp.rightCol}`] = entry
          cellDiffMap[`${dRow}:${cmp.rightCol}`] = entry
        }
      } else {
        stats.truncated = true
      }
    }
  }

  // ---- 构造左右两份尺寸完全统一的 Univer 快照 ----
  const maxCol = Math.max(left.maxCol, right.maxCol, 1)
  const bandCols = Math.min(Math.max(maxCol, 8), 160)
  const rowCount = Math.max(50, displayRows.length + 5)
  const columnCount = Math.max(20, maxCol + 2)

  const leftStyles: Record<string, IStyleData> = {}
  const rightStyles: Record<string, IStyleData> = {}
  const internLeft = createStylePool(leftStyles)
  const internRight = createStylePool(rightStyles)

  const leftCellData: IWorksheetData['cellData'] = {}
  const rightCellData: IWorksheetData['cellData'] = {}
  const leftRowData: IWorksheetData['rowData'] = {}
  const rightRowData: IWorksheetData['rowData'] = {}
  const leftColData: IWorksheetData['columnData'] = {}
  const rightColData: IWorksheetData['columnData'] = {}

  const defaultRowHeight = Math.max(
    left.sheet?.defaultRowHeight ?? 20,
    right.sheet?.defaultRowHeight ?? 20,
  )
  const defaultColumnWidth = Math.max(
    left.sheet?.defaultColumnWidth ?? 72,
    right.sheet?.defaultColumnWidth ?? 72,
  )

  for (let c = 0; c < columnCount; c++) {
    const lw = left.sheet?.columnData?.[c]?.w
    const rw = right.sheet?.columnData?.[c]?.w
    const w = lw !== undefined && rw !== undefined ? Math.max(lw, rw) : (lw ?? rw)
    const lhd = left.sheet?.columnData?.[c]?.hd
    const rhd = right.sheet?.columnData?.[c]?.hd
    const hd = lhd === 1 && rhd === 1 ? 1 : 0
    if (w !== undefined || hd) {
      const info: Partial<IColumnData> = {}
      if (w !== undefined) info.w = w
      if (hd) info.hd = 1
      leftColData[c] = { ...info }
      rightColData[c] = { ...info }
    }
  }

  const leftSrcCells = left.sheet?.cellData ?? {}
  const rightSrcCells = right.sheet?.cellData ?? {}
  const foldStyleLeft = internLeft(FOLD_STYLE)
  const foldStyleRight = internRight(FOLD_STYLE)
  const placeholderStyleLeft = internLeft({ bg: { rgb: PLACEHOLDER_BG } })
  const placeholderStyleRight = internRight({ bg: { rgb: PLACEHOLDER_BG } })

  for (let dRow = 0; dRow < displayRows.length; dRow++) {
    const meta = displayRows[dRow]!

    if (meta.kind === 'fold') {
      const label = meta.foldKind === 'diff'
        ? `⋯ 已省略 ${meta.omittedCount ?? 0} 行差异内容 ⋯`
        : `⋯ 已省略 ${meta.omittedCount ?? 0} 行未变化内容 ⋯`
      leftRowData[dRow] = { h: 24 }
      rightRowData[dRow] = { h: 24 }
      const lRow: Record<number, ICellData> = {}
      const rRow: Record<number, ICellData> = {}
      for (let c = 0; c < bandCols; c++) {
        lRow[c] = c === 0 ? { v: label, t: 1, s: foldStyleLeft } : { s: foldStyleLeft }
        rRow[c] = c === 0 ? { v: label, t: 1, s: foldStyleRight } : { s: foldStyleRight }
      }
      leftCellData[dRow] = lRow
      rightCellData[dRow] = rRow
      continue
    }

    const lh = meta.leftRow !== null ? left.sheet?.rowData?.[meta.leftRow]?.h : undefined
    const rh = meta.rightRow !== null ? right.sheet?.rowData?.[meta.rightRow]?.h : undefined
    const unifiedH = lh !== undefined && rh !== undefined ? Math.max(lh, rh) : (lh ?? rh)
    if (unifiedH !== undefined) {
      leftRowData[dRow] = { h: unifiedH }
      rightRowData[dRow] = { h: unifiedH }
    }

    const lColDiffs = leftRowCellDiffs.get(dRow)
    const rColDiffs = rightRowCellDiffs.get(dRow)
    const isLeftPlaceholder = meta.leftRow === null
    const isRightPlaceholder = meta.rightRow === null
    const lSrcRow = meta.leftRow !== null ? leftSrcCells[meta.leftRow] : undefined
    const rSrcRow = meta.rightRow !== null ? rightSrcCells[meta.rightRow] : undefined

    const lOutRow: Record<number, ICellData> = {}
    const rOutRow: Record<number, ICellData> = {}

    if (isLeftPlaceholder) {
      for (let c = 0; c < bandCols; c++) lOutRow[c] = { s: placeholderStyleLeft }
    }
    if (isRightPlaceholder) {
      for (let c = 0; c < bandCols; c++) rOutRow[c] = { s: placeholderStyleRight }
    }

    if (!isLeftPlaceholder && meta.kind === 'deleted') {
      const bandStyle = internLeft(composeCellStyle(undefined, 'row-deleted', options.preserveStyles, false))
      for (let c = 0; c < bandCols; c++) lOutRow[c] = { s: bandStyle }
    }
    if (!isRightPlaceholder && meta.kind === 'added') {
      const bandStyle = internRight(composeCellStyle(undefined, 'row-added', options.preserveStyles, false))
      for (let c = 0; c < bandCols; c++) rOutRow[c] = { s: bandStyle }
    }

    const leftWriteCols = new Set<number>()
    if (lSrcRow) for (const cKey of Object.keys(lSrcRow)) leftWriteCols.add(Number(cKey))
    if (lColDiffs) for (const c of lColDiffs.keys()) leftWriteCols.add(c)

    if (!isLeftPlaceholder) {
      for (const c of leftWriteCols) {
        if (!Number.isInteger(c) || c < 0) continue
        const diffKind = lColDiffs?.get(c) ?? null
        const src = lSrcRow?.[c]
        const formula = extractFormula(src)
        const baseStyle = resolveStyle(left.workbook, src?.s)
        const highlight: DiffKind | 'row-deleted' | null = diffKind === 'added'
          ? null
          : diffKind ?? (meta.kind === 'deleted' ? 'row-deleted' : null)
        const showFormula = Boolean(options.showFormulas && formula)
        const styleId = internLeft(composeCellStyle(baseStyle, highlight, options.preserveStyles, showFormula))
        if (src || styleId) {
          const outCell: ICellData = {}
          if (showFormula) {
            outCell.v = formula
            outCell.t = 1
          } else if (src?.v !== undefined) {
            outCell.v = src.v
            if (src.t !== undefined) outCell.t = src.t
          }
          if (styleId) outCell.s = styleId
          if (src?.custom) outCell.custom = src.custom
          lOutRow[c] = outCell
        }
      }
    }

    const rightWriteCols = new Set<number>()
    if (rSrcRow) for (const cKey of Object.keys(rSrcRow)) rightWriteCols.add(Number(cKey))
    if (rColDiffs) for (const c of rColDiffs.keys()) rightWriteCols.add(c)

    if (!isRightPlaceholder) {
      for (const c of rightWriteCols) {
        if (!Number.isInteger(c) || c < 0) continue
        const diffKind = rColDiffs?.get(c) ?? null
        const src = rSrcRow?.[c]
        const formula = extractFormula(src)
        const baseStyle = resolveStyle(right.workbook, src?.s)
        const highlight: DiffKind | 'row-added' | null = diffKind ?? (meta.kind === 'added' ? 'row-added' : null)
        const showFormula = Boolean(options.showFormulas && formula)
        const styleId = internRight(composeCellStyle(baseStyle, highlight, options.preserveStyles, showFormula))
        if (src || styleId) {
          const outCell: ICellData = {}
          if (showFormula) {
            outCell.v = formula
            outCell.t = 1
          } else if (src?.v !== undefined) {
            outCell.v = src.v
            if (src.t !== undefined) outCell.t = src.t
          }
          if (styleId) outCell.s = styleId
          if (src?.custom) outCell.custom = src.custom
          rOutRow[c] = outCell
        }
      }
    }

    if (Object.keys(lOutRow).length) leftCellData[dRow] = lOutRow
    if (Object.keys(rOutRow).length) rightCellData[dRow] = rOutRow
  }

  const isLeftIdentity = !isFoldedMode && displayRows.every((r, idx) => r.leftRow === idx)
  const isRightIdentity = !isFoldedMode && displayRows.every((r, idx) => r.rightRow === idx)
  const leftMerges = remapMerges(left.sheet?.mergeData, leftOrigToDisplay, isLeftIdentity)
  const rightMerges = remapMerges(right.sheet?.mergeData, rightOrigToDisplay, isRightIdentity)
  if (leftMerges.dropped > 0 || rightMerges.dropped > 0) {
    notices.push('部分跨行合并单元格在行对齐或折叠模式下已自动展开显示；如需查看原始合并效果，可切换为「按坐标对齐」。')
  }

  const foldEndCol = Math.min(Math.max(bandCols - 1, 0), 7)
  if (foldEndCol > 0) {
    for (let dRow = 0; dRow < displayRows.length; dRow++) {
      if (displayRows[dRow]!.kind === 'fold') {
        const range: IRange = { startRow: dRow, endRow: dRow, startColumn: 0, endColumn: foldEndCol }
        leftMerges.merges.push(range)
        rightMerges.merges.push({ ...range })
      }
    }
  }

  const baseFreeze = left.sheet?.freeze ?? right.sheet?.freeze
  let freeze = { xSplit: 0, ySplit: 0, startRow: -1, startColumn: -1 }
  if (baseFreeze && (baseFreeze.xSplit > 0 || baseFreeze.ySplit > 0)) {
    const canKeepY = baseFreeze.ySplit === 0 || (
      !isFoldedMode
      && displayRows.length >= baseFreeze.ySplit
      && displayRows.slice(0, baseFreeze.ySplit).every((r, idx) => r.leftRow === idx && r.rightRow === idx)
    )
    const ySplit = canKeepY ? baseFreeze.ySplit : 0
    const xSplit = baseFreeze.xSplit
    freeze = {
      xSplit,
      ySplit,
      startRow: ySplit > 0 ? ySplit : -1,
      startColumn: xSplit > 0 ? xSplit : -1,
    }
  }

  const stamp = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`
  const makeWorkbook = (
    side: 'left' | 'right',
    srcWb: IWorkbookData | null,
    srcSheet: Partial<IWorksheetData> | null,
    styles: Record<string, IStyleData>,
    cellData: IWorksheetData['cellData'],
    rowData: IWorksheetData['rowData'],
    columnData: IWorksheetData['columnData'],
    mergeData: IRange[],
  ): IWorkbookData => ({
    id: `cmp-${side}-${stamp}`,
    name: srcWb?.name ?? sheetTitle,
    appVersion: '1.3.1',
    locale: 'zhCN' as IWorkbookData['locale'],
    dateSystem: srcWb?.dateSystem ?? ('date1900' as IWorkbookData['dateSystem']),
    defaultStyle: srcWb?.defaultStyle ?? { ff: 'Arial', fs: 11, vt: 3 },
    styles,
    sheetOrder: [`cmp-sheet-${side}`],
    sheets: {
      [`cmp-sheet-${side}`]: {
        id: `cmp-sheet-${side}`,
        name: srcSheet?.name ?? sheetTitle,
        tabColor: srcSheet?.tabColor ?? '',
        hidden: 0,
        rowCount,
        columnCount,
        defaultRowHeight,
        defaultColumnWidth,
        zoomRatio: 1,
        scrollTop: 0,
        scrollLeft: 0,
        freeze,
        rowHeader: { width: 48, hidden: 0 },
        columnHeader: { height: 24, hidden: 0 },
        showGridlines: 1,
        rightToLeft: srcSheet?.rightToLeft ?? 0,
        cellData,
        rowData,
        columnData,
        mergeData,
      },
    },
  })

  return {
    leftWorkbook: makeWorkbook('left', left.workbook, left.sheet, leftStyles, leftCellData, leftRowData, leftColData, leftMerges.merges),
    rightWorkbook: makeWorkbook('right', right.workbook, right.sheet, rightStyles, rightCellData, rightRowData, rightColData, rightMerges.merges),
    diffs,
    cellDiffMap,
    rowMap: displayRows,
    stats,
    effectiveAlignMode: effectiveMode,
    notices,
  }
}
