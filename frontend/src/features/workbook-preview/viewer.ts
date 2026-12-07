import { UniverSheetsCorePreset } from '@univerjs/preset-sheets-core'
import zhCN from '@univerjs/preset-sheets-core/locales/zh-CN'
import { createUniver, LocaleType, type IRange, type IWorkbookData } from '@univerjs/presets'

import '@univerjs/preset-sheets-core/lib/index.css'

import { autoFitSheetRows, createRenderedGate, prepareFormulaWaiter } from './autoFitRows'
import { rowsToRanges } from './sheetTools'

export interface WorkbookViewer {
  /** 显示一张工作表：换掉当前显示的内容，不重新创建整个查看器 */
  show(snapshot: IWorkbookData): Promise<void>
  setZoom(ratio: number): void
  getZoom(): number
  onZoom(handler: (ratio: number) => void): () => void
  /** 定位并选中目标单元格 */
  focusCell(row: number, col: number, scroll?: boolean): void
  /** 批量应用筛选隐藏行（保持只读，不破坏原表自带隐藏行） */
  applyHiddenRows(hiddenRows: Set<number>): void
  /** 获取/设置冻结表头行数 */
  getFrozenRows(): number
  setFrozenRows(rows: number): void
  /** 获取/设置网格线显隐 */
  getShowGridlines(): boolean
  setShowGridlines(show: boolean): void
  /** 监听选区变化（用于自动定位筛选列与选区汇总） */
  onSelection(handler: (selections: IRange[]) => void): () => void
  dispose(): void
}

/**
 * Viewer-only preset. Permission enforcement also covers keyboard editing.
 * 一次只显示一张工作表（只含这张表的快照），原生底栏已关闭，由页面在同一行统一提供 Sheet 标签与缩放控件，
 * 顶部由 WorkbookToolbar 提供搜索、列筛选、冻结表头与网格线等只读查看工具。
 */
export function createViewer(container: HTMLElement): WorkbookViewer {
  const { univer, univerAPI } = createUniver({
    locale: LocaleType.ZH_CN,
    locales: { [LocaleType.ZH_CN]: zhCN },
    presets: [UniverSheetsCorePreset({
      container,
      header: false,
      toolbar: false,
      contextMenu: false,
      disableAutoFocus: true,
      formulaBar: true,
      footer: false,
      formula: { initialFormulaComputing: 1 }, // WHEN_EMPTY：仅对无缓存结果的公式实时计算
    })],
  })
  // 只读预览：禁止编辑但静默拦截，双击或误按键时不弹出「该范围已被保护」提示框
  univerAPI.setPermissionDialogVisible(false)
  const renderedGate = createRenderedGate(univerAPI)
  let current: string | undefined
  let currentSheetId: string | undefined
  let currentColCount = 1
  let currentFilterHidden = new Set<number>()
  let disposed = false
  let unitSeq = 0
  let suppressZoom = false
  let zoomTimer: ReturnType<typeof setTimeout> | undefined
  const zoomListeners = new Set<(ratio: number) => void>()
  const selectionListeners = new Set<(selections: IRange[]) => void>()

  const zoomSub = univerAPI.addEvent(univerAPI.Event.SheetZoomChanged, (params) => {
    if (suppressZoom || !zoomListeners.size) return
    const ratio = params.zoom
    if (typeof ratio === 'number' && Number.isFinite(ratio)) {
      for (const fn of zoomListeners) fn(ratio)
    }
  })

  const selectionSub = univerAPI.addEvent(univerAPI.Event.SelectionChanged, (params) => {
    if (!selectionListeners.size) return
    const ranges = (params.selections ?? []).map((sel): IRange => ({
      startRow: sel.startRow,
      endRow: sel.endRow,
      startColumn: sel.startColumn,
      endColumn: sel.endColumn,
    }))
    for (const fn of selectionListeners) fn(ranges)
  })

  function setZoom(ratio: number) {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet) return
    const clamped = Math.min(2, Math.max(0.5, ratio))
    suppressZoom = true
    clearTimeout(zoomTimer)
    try {
      sheet.zoom(clamped)
    } finally {
      zoomTimer = setTimeout(() => { suppressZoom = false }, 50)
    }
  }

  function getZoom(): number {
    return univerAPI.getActiveWorkbook()?.getActiveSheet()?.getZoom() ?? 1
  }

  function focusCell(row: number, col: number, scroll = true) {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet) return
    const maxR = Math.max(0, sheet.getMaxRows() - 1)
    const maxC = Math.max(0, sheet.getMaxColumns() - 1)
    const safeRow = Math.min(Math.max(0, row), maxR)
    const safeCol = Math.min(Math.max(0, col), maxC)
    if (scroll) {
      sheet.scrollToCell(Math.max(0, safeRow - 3), Math.max(0, safeCol - 1))
    }
    const range = sheet.getRange(safeRow, safeCol, 1, 1)
    sheet.setActiveRange(range)
  }

  function applyHiddenRows(nextHidden: Set<number>) {
    if (!current || !currentSheetId) return
    const toShow: number[] = []
    const toHide: number[] = []

    for (const r of currentFilterHidden) {
      if (!nextHidden.has(r)) toShow.push(r)
    }
    for (const r of nextHidden) {
      if (!currentFilterHidden.has(r)) toHide.push(r)
    }

    if (toShow.length) {
      const ranges = rowsToRanges(toShow, currentColCount)
      if (ranges.length) {
        univerAPI.syncExecuteCommand('sheet.mutation.set-row-visible', {
          unitId: current,
          subUnitId: currentSheetId,
          ranges,
        })
      }
    }
    if (toHide.length) {
      const ranges = rowsToRanges(toHide, currentColCount)
      if (ranges.length) {
        univerAPI.syncExecuteCommand('sheet.mutation.set-row-hidden', {
          unitId: current,
          subUnitId: currentSheetId,
          ranges,
        })
      }
    }
    currentFilterHidden = new Set(nextHidden)
  }

  function getFrozenRows(): number {
    const freeze = univerAPI.getActiveWorkbook()?.getActiveSheet()?.getFreeze()
    return freeze?.ySplit ?? 0
  }

  function setFrozenRows(rows: number) {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet || !current || !currentSheetId) return
    const currentFreeze = sheet.getFreeze()
    const safeRows = Math.max(0, Math.min(rows, Math.max(0, sheet.getMaxRows() - 1)))
    univerAPI.syncExecuteCommand('sheet.mutation.set-frozen', {
      unitId: current,
      subUnitId: currentSheetId,
      ySplit: safeRows,
      xSplit: currentFreeze?.xSplit ?? 0,
      startRow: safeRows > 0 ? safeRows : -1,
      startColumn: (currentFreeze?.xSplit ?? 0) > 0 ? currentFreeze.startColumn : -1,
    })
  }

  function getShowGridlines(): boolean {
    const sheet = univerAPI.getActiveWorkbook()?.getActiveSheet()
    if (!sheet) return true
    return !sheet.hasHiddenGridLines()
  }

  function setShowGridlines(show: boolean) {
    if (!current || !currentSheetId) return
    univerAPI.syncExecuteCommand('sheet.mutation.toggle-gridlines', {
      unitId: current,
      subUnitId: currentSheetId,
      showGridlines: show ? 1 : 0,
    })
  }

  return {
    async show(snapshot) {
      // 先建新的、再销毁旧的：分配唯一 unit id 防止缓存复用快照与未销毁的旧 unit 冲突
      const unitId = `${snapshot.id || 'preview'}-${++unitSeq}`
      const nextSnapshot: IWorkbookData = {
        ...snapshot,
        id: unitId,
      }
      const formulaWaiter = prepareFormulaWaiter(univerAPI, nextSnapshot)
      const workbook = univerAPI.createWorkbook(nextSnapshot)
      const previous = current
      current = workbook.getId()
      const activeSheet = workbook.getActiveSheet()
      currentSheetId = activeSheet?.getSheetId()
      currentColCount = activeSheet?.getMaxColumns() ?? 1
      currentFilterHidden = new Set()
      if (previous) univerAPI.disposeUnit(previous)
      try {
        await renderedGate.wait()
        if (disposed || current !== unitId) return
        await formulaWaiter.wait()
        if (disposed || current !== unitId) return
        autoFitSheetRows(workbook, nextSnapshot)
        workbook.setEditable(false)
        const permission = workbook.getWorkbookPermission()
        await permission.setReadOnly()
        await permission.setPoint(univerAPI.Enum.WorkbookPermissionPoint.CopyContent, true)
      } finally {
        formulaWaiter.dispose()
      }
    },
    setZoom,
    getZoom,
    onZoom(handler) {
      zoomListeners.add(handler)
      return () => zoomListeners.delete(handler)
    },
    focusCell,
    applyHiddenRows,
    getFrozenRows,
    setFrozenRows,
    getShowGridlines,
    setShowGridlines,
    onSelection(handler) {
      selectionListeners.add(handler)
      return () => selectionListeners.delete(handler)
    },
    dispose() {
      disposed = true
      renderedGate.dispose()
      clearTimeout(zoomTimer)
      zoomListeners.clear()
      selectionListeners.clear()
      zoomSub.dispose()
      selectionSub.dispose()
      univer.dispose()
    },
  }
}
