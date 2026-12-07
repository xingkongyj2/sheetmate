import { UniverSheetsCorePreset } from '@univerjs/preset-sheets-core'
import zhCN from '@univerjs/preset-sheets-core/locales/zh-CN'
import { createUniver, LocaleType, type IWorkbookData } from '@univerjs/presets'

import '@univerjs/preset-sheets-core/lib/index.css'

import { autoFitSheetRows, createRenderedGate, prepareFormulaWaiter } from '@/features/workbook-preview/autoFitRows'
import { rowsToRanges } from '@/features/workbook-preview/sheetTools'

export interface ScrollSyncState {
  sheetViewStartRow: number
  sheetViewStartColumn: number
  offsetX: number
  offsetY: number
}

export interface CellPos {
  row: number
  col: number
}

export interface RowHeightChange {
  row: number
  height: number
}

export interface CompareViewer {
  show(snapshot: IWorkbookData, options?: { preserveScroll?: boolean }): Promise<void>
  getScrollState(): ScrollSyncState | null
  setScrollState(state: ScrollSyncState): void
  /** 读取当前工作表指定单行的真实渲染行高 */
  getRowHeight(row: number): number
  /** 读取当前工作表前 rowCount 行的真实渲染行高（含 autoFit 后的自动行高） */
  getRowHeights(rowCount: number): number[]
  /** 批量强制统一指定行的行高（绕过只读拦截，关闭自动行高并写入一致高度，保证左右像素级对齐） */
  syncRowHeights(rowHeights: Record<number, number>): void
  setZoom(ratio: number): void
  getZoom(): number
  focusCell(row: number, col: number, scroll?: boolean): void
  onScroll(handler: (state: ScrollSyncState) => void): () => void
  onSelection(handler: (pos: CellPos) => void): () => void
  onZoom(handler: (ratio: number) => void): () => void
  onRowHeightChange(handler: (changes: RowHeightChange[]) => void): () => void
  dispose(): void
}

/**
 * 专用于双栏比对的只读 Univer 查看器。
 * 隐藏编辑工具栏、公式栏和原生底栏，由比对页在同一行统一提供 Sheet 标签与双栏同步缩放。
 */
export function createCompareViewer(container: HTMLElement): CompareViewer {
  const { univer, univerAPI } = createUniver({
    locale: LocaleType.ZH_CN,
    locales: { [LocaleType.ZH_CN]: zhCN },
    presets: [UniverSheetsCorePreset({
      container,
      header: false,
      toolbar: false,
      contextMenu: false,
      disableAutoFocus: true,
      formulaBar: false,
      footer: false,
      formula: { initialFormulaComputing: 1 },
    })],
  })

  // 只读比对：静默拦截编辑，允许选中并复制单元格内容
  univerAPI.setPermissionDialogVisible(false)
  const renderedGate = createRenderedGate(univerAPI)
  let currentUnitId: string | undefined
  let currentSheetId: string | undefined
  let disposed = false
  let unitSeq = 0
  let suppressScroll = false
  let suppressSelection = false
  let suppressZoom = false
  let suppressRowHeight = false
  let scrollReleaseTimer: ReturnType<typeof setTimeout> | undefined
  let selectionReleaseTimer: ReturnType<typeof setTimeout> | undefined
  let zoomReleaseTimer: ReturnType<typeof setTimeout> | undefined

  const scrollListeners = new Set<(state: ScrollSyncState) => void>()
  const selectionListeners = new Set<(pos: CellPos) => void>()
  const zoomListeners = new Set<(ratio: number) => void>()
  const rowHeightListeners = new Set<(changes: RowHeightChange[]) => void>()

  function readScrollState(): ScrollSyncState | null {
    const workbook = univerAPI.getActiveWorkbook()
    const sheet = workbook?.getActiveSheet()
    if (!sheet) return null
    const state = sheet.getScrollState()
    if (!state) return null
    return {
      sheetViewStartRow: state.sheetViewStartRow ?? 0,
      sheetViewStartColumn: state.sheetViewStartColumn ?? 0,
      offsetX: state.offsetX ?? 0,
      offsetY: state.offsetY ?? 0,
    }
  }

  const scrollSub = univerAPI.addEvent(univerAPI.Event.Scroll, () => {
    if (suppressScroll || !scrollListeners.size) return
    const state = readScrollState()
    if (!state) return
    for (const fn of scrollListeners) fn(state)
  })

  const selectionSub = univerAPI.addEvent(univerAPI.Event.SelectionChanged, (params) => {
    if (suppressSelection || !selectionListeners.size) return
    const first = params.selections?.[0]
    if (!first) return
    const pos: CellPos = { row: first.startRow, col: first.startColumn }
    for (const fn of selectionListeners) fn(pos)
  })

  const zoomSub = univerAPI.addEvent(univerAPI.Event.SheetZoomChanged, (params) => {
    if (suppressZoom || !zoomListeners.size) return
    const ratio = params.zoom
    if (typeof ratio === 'number' && Number.isFinite(ratio)) {
      for (const fn of zoomListeners) fn(ratio)
    }
  })

  // 大表滚动时 Univer 会分批延迟触发 SetWorksheetRowAutoHeightMutation；实时捕获并同步给对侧保持行高一致
  const cmdSub = univerAPI.addEvent(univerAPI.Event.CommandExecuted, (event) => {
    if (suppressRowHeight || !rowHeightListeners.size) return
    if (event.id !== 'sheet.mutation.set-worksheet-row-auto-height') return
    const params = event.params as {
      unitId?: string
      subUnitId?: string
      rowsAutoHeightInfo?: Array<{ row?: number; autoHeight?: number }>
    } | undefined
    if (!params || params.unitId !== currentUnitId || params.subUnitId !== currentSheetId) return
    const list = params.rowsAutoHeightInfo
    if (!Array.isArray(list) || !list.length) return
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    const changes: RowHeightChange[] = []
    for (const item of list) {
      if (typeof item.row !== 'number' || !Number.isInteger(item.row) || item.row < 0) continue
      const measured = sheet ? sheet.getRowHeight(item.row) : (item.autoHeight ?? 20)
      const h = typeof item.autoHeight === 'number' && Number.isFinite(item.autoHeight)
        ? Math.max(measured, item.autoHeight)
        : measured
      if (Number.isFinite(h) && h > 0) changes.push({ row: item.row, height: h })
    }
    if (!changes.length) return
    for (const fn of rowHeightListeners) fn(changes)
  })

  function getRowHeight(row: number): number {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet || row < 0 || row >= sheet.getMaxRows()) return 20
    return sheet.getRowHeight(row)
  }

  function getRowHeights(rowCount: number): number[] {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet || rowCount <= 0) return []
    const limit = Math.min(rowCount, sheet.getMaxRows())
    const heights = new Array<number>(limit)
    for (let r = 0; r < limit; r++) {
      heights[r] = sheet.getRowHeight(r)
    }
    return heights
  }

  function syncRowHeights(rowHeights: Record<number, number>) {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet || !currentUnitId || !currentSheetId) return
    const maxRows = sheet.getMaxRows()
    const changedRows: number[] = []
    const sanitized: Record<number, number> = {}

    for (const [k, rawH] of Object.entries(rowHeights)) {
      const r = Number(k)
      if (!Number.isInteger(r) || r < 0 || r >= maxRows || !Number.isFinite(rawH)) continue
      changedRows.push(r)
      sanitized[r] = Math.max(16, Math.round(rawH))
    }
    if (!changedRows.length) return

    const ranges = rowsToRanges(changedRows, sheet.getMaxColumns())
    if (!ranges.length) return
    // 两栏同步关闭这些行的 auto-height（ia=0）并写入相同的行高，防止缩放或重绘时再次产生高度差
    suppressRowHeight = true
    try {
      univerAPI.syncExecuteCommand('sheet.mutation.set-worksheet-row-is-auto-height', {
        unitId: currentUnitId,
        subUnitId: currentSheetId,
        ranges,
        autoHeightInfo: 0,
      })
      univerAPI.syncExecuteCommand('sheet.mutation.set-worksheet-row-height', {
        unitId: currentUnitId,
        subUnitId: currentSheetId,
        ranges,
        rowHeight: sanitized,
      })
    } finally {
      suppressRowHeight = false
    }
  }

  function setZoom(ratio: number) {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet) return
    const clamped = Math.min(2, Math.max(0.5, ratio))
    suppressZoom = true
    clearTimeout(zoomReleaseTimer)
    try {
      sheet.zoom(clamped)
    } finally {
      zoomReleaseTimer = setTimeout(() => { suppressZoom = false }, 50)
    }
  }

  function getZoom(): number {
    return univerAPI.getActiveWorkbook()?.getActiveSheet()?.getZoom() ?? 1
  }

  function setScrollState(state: ScrollSyncState) {
    if (!currentUnitId || !currentSheetId) return
    suppressScroll = true
    clearTimeout(scrollReleaseTimer)
    try {
      void univerAPI.executeCommand('sheet.command.scroll-view', {
        unitId: currentUnitId,
        sheetId: currentSheetId,
        sheetViewStartRow: state.sheetViewStartRow,
        sheetViewStartColumn: state.sheetViewStartColumn,
        offsetX: state.offsetX,
        offsetY: state.offsetY,
      })
    } finally {
      scrollReleaseTimer = setTimeout(() => { suppressScroll = false }, 40)
    }
  }

  function focusCell(row: number, col: number, scroll = true) {
    const workbook = univerAPI.getActiveWorkbook()
    const sheet = workbook?.getActiveSheet()
    if (!sheet) return
    const maxR = Math.max(0, sheet.getMaxRows() - 1)
    const maxC = Math.max(0, sheet.getMaxColumns() - 1)
    const safeRow = Math.min(Math.max(0, row), maxR)
    const safeCol = Math.min(Math.max(0, col), maxC)

    suppressSelection = true
    clearTimeout(selectionReleaseTimer)
    if (scroll) {
      suppressScroll = true
      clearTimeout(scrollReleaseTimer)
    }
    try {
      if (scroll) {
        // 留出少量上方和左侧上下文，避免目标格死贴画布最边缘
        sheet.scrollToCell(Math.max(0, safeRow - 3), Math.max(0, safeCol - 1))
      }
      const range = sheet.getRange(safeRow, safeCol, 1, 1)
      sheet.setActiveRange(range)
    } finally {
      selectionReleaseTimer = setTimeout(() => { suppressSelection = false }, 50)
      if (scroll) scrollReleaseTimer = setTimeout(() => { suppressScroll = false }, 80)
    }
  }

  return {
    async show(snapshot, options) {
      const savedScroll = options?.preserveScroll ? readScrollState() : null
      suppressScroll = true
      suppressSelection = true
      clearTimeout(scrollReleaseTimer)
      clearTimeout(selectionReleaseTimer)

      // 始终分配新的 unit id：Worker 缓存复用的同一快照或重试加载不会与尚未销毁的旧 unit 冲突
      const unitId = `${snapshot.id || 'cmp'}-${++unitSeq}`
      const nextSnapshot: IWorkbookData = {
        ...snapshot,
        id: unitId,
      }
      const formulaWaiter = prepareFormulaWaiter(univerAPI, nextSnapshot)
      const workbook = univerAPI.createWorkbook(nextSnapshot)
      const previous = currentUnitId
      currentUnitId = workbook.getId()
      currentSheetId = workbook.getActiveSheet()?.getSheetId()
      if (previous) univerAPI.disposeUnit(previous)

      try {
        await renderedGate.wait()
        if (disposed || currentUnitId !== unitId) return
        await formulaWaiter.wait()
        if (disposed || currentUnitId !== unitId) return
        autoFitSheetRows(workbook, nextSnapshot)
        workbook.setEditable(false)
        const permission = workbook.getWorkbookPermission()
        await permission.setReadOnly()
        await permission.setPoint(univerAPI.Enum.WorkbookPermissionPoint.CopyContent, true)
      } finally {
        formulaWaiter.dispose()
        if (!disposed && currentUnitId === unitId) {
          if (savedScroll) {
            requestAnimationFrame(() => setScrollState(savedScroll))
          }
          scrollReleaseTimer = setTimeout(() => { suppressScroll = false }, 80)
          selectionReleaseTimer = setTimeout(() => { suppressSelection = false }, 80)
        }
      }
    },
    getScrollState: readScrollState,
    setScrollState,
    getRowHeight,
    getRowHeights,
    syncRowHeights,
    setZoom,
    getZoom,
    focusCell,
    onScroll(handler) {
      scrollListeners.add(handler)
      return () => scrollListeners.delete(handler)
    },
    onSelection(handler) {
      selectionListeners.add(handler)
      return () => selectionListeners.delete(handler)
    },
    onZoom(handler) {
      zoomListeners.add(handler)
      return () => zoomListeners.delete(handler)
    },
    onRowHeightChange(handler) {
      rowHeightListeners.add(handler)
      return () => rowHeightListeners.delete(handler)
    },
    dispose() {
      disposed = true
      renderedGate.dispose()
      clearTimeout(scrollReleaseTimer)
      clearTimeout(selectionReleaseTimer)
      clearTimeout(zoomReleaseTimer)
      scrollListeners.clear()
      selectionListeners.clear()
      zoomListeners.clear()
      rowHeightListeners.clear()
      scrollSub.dispose()
      selectionSub.dispose()
      zoomSub.dispose()
      cmdSub.dispose()
      univer.dispose()
    },
  }
}
