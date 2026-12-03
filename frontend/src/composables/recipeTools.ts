import type { RecipeToolKind } from '@/api/types'

import { SCRIPT_TITLE_LIMIT, shortenTitle } from './scriptPresentation'

interface RecipeTool {
  kind?: RecipeToolKind
  formula?: string
  formula_kind?: string
}

/** 兼容尚未携带 kind 的历史流程。 */
export function recipeToolKind(step: RecipeTool): RecipeToolKind {
  if (step.kind) return step.kind
  if (step.formula === 'logic_description') return 'logic'
  if (step.formula === 'python_script') return 'python'
  if (step.formula === 'custom_sql') return 'sql'
  return 'formula'
}

export function recipeToolLabel(step: RecipeTool): string {
  const kind = recipeToolKind(step)
  if (kind === 'logic') return '逻辑描述'
  if (kind === 'python') return 'Python 脚本'
  if (kind === 'sql') return 'SQL'
  return step.formula_kind === 'customer' ? '客户公式' : '内置公式'
}

export function outputRuleSummary(rule: {
  mode?: 'fixed' | 'dynamic'
  pattern?: string
  extensions?: string[]
  min_count?: number
  max_count?: number | null
  sample_names?: string[]
  sample_count?: number | null
}): string {
  if (rule.mode !== 'dynamic') return '固定文件'
  const lo = rule.min_count ?? 1
  const hi = rule.max_count
  const countText = hi === null || hi === undefined
    ? (lo === 0 ? '数量不限' : `≥${lo} 个文件`)
    : lo === hi
      ? `固定 ${lo} 个（文件名动态）`
      : `${lo}~${hi} 个文件`
  const parts = [countText]
  if (rule.pattern && rule.pattern !== '*') parts.push(rule.pattern)
  else if (rule.extensions?.length) parts.push(rule.extensions.join('/'))
  else parts.push('文件名不限')
  if (rule.sample_names?.length) {
    parts.push(rule.sample_count && rule.sample_count > 1 ? `参考 ${rule.sample_names[0]} 等 ${rule.sample_count} 个` : `参考 ${rule.sample_names[0]}`)
  }
  return parts.join(' · ')
}

/** 步骤标题：Python 脚本步骤的标题最多 15 个字（过长时在标点处收短），其他步骤原样显示。 */
export function recipeStepTitle(step: RecipeTool & { name: string }): string {
  return recipeToolKind(step) === 'python' ? shortenTitle(step.name, SCRIPT_TITLE_LIMIT, step.name) : step.name
}
