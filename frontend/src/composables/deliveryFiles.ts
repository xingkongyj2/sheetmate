import type { RecipeArtifact } from '../api/types.ts'
import type { FileArtifact, RecipeProgress } from './chatModel.ts'

export type FileDeliveryStatus = 'candidate' | 'final' | 'intermediate' | 'superseded'

/** 输出文件超过该数量时自动汇聚为文件夹展示，避免平铺刷屏。 */
export const OUTPUT_FOLDER_THRESHOLD = 3

/** Explicit file requests may inspect a retained intermediate; automatic deliveries show final files only. */
export function isDeliveredFile(file: { delivery_status?: FileDeliveryStatus; intermediate?: boolean; explicit?: boolean }): boolean {
  return file.explicit === true || (!file.intermediate && file.delivery_status !== 'candidate' &&
    file.delivery_status !== 'intermediate' && file.delivery_status !== 'superseded')
}

/** 文件页的输出列表：只要已确认的最终结果，未核验候选、环节过程文件和已被替换的旧结果均不展示。 */
export function isDeliveredOutput(file: { delivery_status?: FileDeliveryStatus; intermediate?: boolean; step_id?: number | null }): boolean {
  return !file.intermediate && file.step_id == null
    && file.delivery_status !== 'candidate'
    && file.delivery_status !== 'intermediate'
    && file.delivery_status !== 'superseded'
}

export interface OutputFileLike {
  file_id: string
  filename: string
  download_url?: string
  created_at?: string | null
  run_id?: string | null
  batch_label?: string | null
}

export interface OutputFolderEntry<T extends OutputFileLike> {
  kind: 'folder'
  key: string
  name: string
  runId: string | null
  createdAt: string | null
  files: T[]
}

export interface OutputSingleEntry<T extends OutputFileLike> {
  kind: 'file'
  key: string
  file: T
}

export type OutputDisplayEntry<T extends OutputFileLike> = OutputSingleEntry<T> | OutputFolderEntry<T>

function fileStem(filename: string): string {
  const dot = filename.lastIndexOf('.')
  return dot > 0 ? filename.slice(0, dot) : filename
}

function commonFilenamePrefix(names: string[]): string {
  const stems = names.map((name) => fileStem(name.trim())).filter(Boolean)
  if (stems.length < 2) return ''
  let prefix = stems[0]!
  for (let i = 1; i < stems.length; i++) {
    const current = stems[i]!
    let len = 0
    const max = Math.min(prefix.length, current.length)
    while (len < max && prefix[len] === current[len]) len++
    prefix = prefix.slice(0, len)
    if (!prefix) return ''
  }
  // 去掉末尾的连接符、括号和被截断的数字片段（例如「某公司_77」→「某公司」）
  prefix = prefix.replace(/[\s_\-.·—(/（[【]+$/, '')
  prefix = prefix.replace(/[\s_\-.·—]+\d+$/, '')
  prefix = prefix.replace(/[\s_\-.·—(/（[【]+$/, '').trim()
  if (prefix.length < 3 || !/[\u4e00-\u9fffA-Za-z]/.test(prefix)) return ''
  return prefix.length > 32 ? prefix.slice(0, 32) : prefix
}

function newestCreatedAt(files: OutputFileLike[]): string | null {
  let latest: string | null = null
  for (const file of files) {
    if (!file.created_at) continue
    if (!latest || file.created_at > latest) latest = file.created_at
  }
  return latest
}

/** 为汇聚文件夹推导可读名称：优先批次标题，其次公共文件名前缀，最后兜底文案。 */
export function inferOutputFolderName(
  files: { filename: string; batch_label?: string | null }[],
  fallback = '输出结果文件夹',
): string {
  const labels = [...new Set(files.map((file) => file.batch_label?.trim()).filter((value): value is string => Boolean(value)))]
  if (labels.length === 1 && labels[0]!) {
    const label = labels[0]!
    return label.length > 32 ? `${label.slice(0, 32)}…` : label
  }
  const prefix = commonFilenamePrefix(files.map((file) => file.filename))
  if (prefix) return prefix
  return fallback
}

/**
 * 将输出文件列表整理为展示条目：
 * - 总数 <= 3（OUTPUT_FOLDER_THRESHOLD）：直接平铺展示单文件；
 * - 总数 > 3：按 run_id 聚合，超过 3 个文件的批次各自聚为一个可打开的文件夹；
 *   其余零散输出文件如果本身也超过 3 个，一并聚为一个文件夹，保证列表永不平铺刷屏。
 */
export function groupOutputFiles<T extends OutputFileLike>(
  files: T[],
  options: { threshold?: number; fallbackName?: string } = {},
): OutputDisplayEntry<T>[] {
  const threshold = options.threshold ?? OUTPUT_FOLDER_THRESHOLD
  const fallbackName = options.fallbackName ?? '输出结果文件夹'
  if (files.length <= threshold) {
    return files.map((file) => ({ kind: 'file', key: file.file_id, file }))
  }
  const byRun = new Map<string, T[]>()
  for (const file of files) {
    const rid = file.run_id?.trim()
    if (!rid) continue
    const list = byRun.get(rid)
    if (list) list.push(file)
    else byRun.set(rid, [file])
  }
  const folderRunIds = new Set<string>()
  for (const [rid, list] of byRun.entries()) {
    if (list.length > threshold) folderRunIds.add(rid)
  }
  const standalone = files.filter((file) => !file.run_id?.trim() || !folderRunIds.has(file.run_id.trim()))
  const foldStandalone = standalone.length > threshold

  const entries: OutputDisplayEntry<T>[] = []
  const emittedRuns = new Set<string>()
  let emittedStandalone = false

  for (const file of files) {
    const rid = file.run_id?.trim() ?? ''
    if (rid && folderRunIds.has(rid)) {
      if (emittedRuns.has(rid)) continue
      emittedRuns.add(rid)
      const items = byRun.get(rid)!
      entries.push({
        kind: 'folder',
        key: `folder:run:${rid}`,
        name: inferOutputFolderName(items, fallbackName),
        runId: rid,
        createdAt: newestCreatedAt(items),
        files: items,
      })
    } else if (foldStandalone) {
      if (emittedStandalone) continue
      emittedStandalone = true
      entries.push({
        kind: 'folder',
        key: 'folder:standalone',
        name: inferOutputFolderName(standalone, folderRunIds.size ? '其他输出文件' : fallbackName),
        runId: null,
        createdAt: newestCreatedAt(standalone),
        files: standalone,
      })
    } else {
      entries.push({ kind: 'file', key: file.file_id, file })
    }
  }
  return entries
}

export function progressDeliveryFiles(progress: RecipeProgress): FileArtifact[] {
  const files = progress.files ?? (progress.file ? [progress.file] : [])
  return [...new Map(files.filter(isDeliveredFile).map((file) => [file.file_id, file])).values()]
}

interface RunDeliverySource {
  output_file_id?: string | null
  validation?: { files?: RecipeArtifact[] }
}

/** Older runs may only store a primary pointer; known intermediate files never qualify as that fallback. */
export function primaryRunDeliveryId(run: RunDeliverySource | null): string | null {
  const primary = run?.output_file_id
  if (!primary) return null
  return run?.validation?.files?.some((file) => file.file_id === primary && !isDeliveredFile(file)) ? null : primary
}

export function runDeliveryFiles(run: RunDeliverySource | null): { id: string; name: string }[] {
  const files = new Map((run?.validation?.files ?? [])
    .filter(isDeliveredFile)
    .flatMap((file) => file.file_id ? [[file.file_id, { id: file.file_id, name: file.filename || file.name || '运行结果' }] as const] : []))
  const primary = primaryRunDeliveryId(run)
  if (primary && !files.has(primary)) return [{ id: primary, name: '运行结果' }, ...files.values()]
  return [...files.values()]
}
