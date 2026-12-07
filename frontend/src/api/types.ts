/** 后端接口的数据类型（与 backend/sheetmate/services/*.py 的返回结构一致） */

export interface User {
  id: number
  account: string
  display_name: string
  avatar?: string // 头像（data URL），没设置是空
  role: 'admin' | 'member'
  role_label?: string
  profile: Record<string, unknown>
  onboarded: boolean
}

export interface ColumnBrief {
  name: string
  dtype: string
}

export interface SheetBrief {
  sheet: string
  rows: number
  cols: number
  header?: { header_row: number; header_rows: number; title: string }
  columns: ColumnBrief[]
}

export interface FileInfo {
  file_id: string
  filename: string
  kind: 'input' | 'expected' | 'output'
  kind_label: string
  size: number
  customer_id: string | null
  conversation_id: string | null
  run_id: string | null
  created_at: string | null
  sheets: SheetBrief[]
  download_url: string
  media_type?: string
  preview_url?: string | null
  archive?: boolean
  entry_count?: number
  batch_label?: string | null
  intermediate?: boolean
  delivery_status?: 'candidate' | 'final' | 'intermediate' | 'superseded'
  superseded_by_file_ids?: string[]
  step_id?: number | null
  step_name?: string | null
}

export type RecipeToolKind = 'formula' | 'sql' | 'python' | 'logic'
export type RecipeInputKind = 'table' | 'file'

export interface OutputFileRule {
  mode: 'fixed' | 'dynamic'
  name?: string
  ref?: string
  pattern?: string
  extensions?: string[]
  min_count?: number
  max_count?: number | null
  description?: string
  sample_names?: string[]
  sample_count?: number | null
}

export interface ScriptReference {
  script_id: string
  script_title: string
  script_filename: string
}

export interface ScriptFile extends ScriptReference {
  code: string
}

export interface RecipeArtifact {
  step_id: number
  ref: string
  name: string
  path?: string
  file_id?: string
  filename?: string
  download_url?: string
  delivery_status?: 'candidate' | 'final' | 'intermediate' | 'superseded'
  intermediate?: boolean
}

export interface FlowStep {
  id: number
  name: string
  action: string
  formula: string
  kind?: RecipeToolKind
  formula_kind: 'builtin' | 'customer'
  description: string
  output: string
  inputs: string[]
  params?: Record<string, unknown>
  script_id?: string
  script_title?: string
  script_filename?: string
  instruction?: string
  output_file_rules?: OutputFileRule[]
}

export interface FlowOutputFile {
  name: string
  ref: string
  source: string
  sources: string[]
  file_id?: string
  download_url?: string
  mode?: 'fixed' | 'dynamic'
  rule_id?: string
  pattern?: string
  extensions?: string[]
  min_count?: number
  max_count?: number | null
  description?: string
  sample_names?: string[]
  sample_count?: number | null
  step_id?: number
  batch_count?: number
  batch_file_ids?: string[]
}

export interface RecipeFlowData {
  inputs: { alias: string; kind?: RecipeInputKind; description: string; file_pattern: string; source_file?: string; sheet?: string | null }[]
  input_files?: { name: string; aliases: string[]; file_pattern: string; file_id?: string }[]
  steps: FlowStep[]
  outputs: { name: string; source: string }[]
  output_files?: FlowOutputFile[]
}

/** 流程的一个保存版本（新的在前）；latest 是最新版本，也就是当前使用的版本。 */
export interface RecipeVersion {
  version: number
  created_at: string
  steps: number
  note: string
  created_by?: 'ai' | 'human' | string
  conversation_id?: string | null
  runs?: number
  latest?: boolean
}

/** 某个版本和上一版相比改了什么；第一版没有上一版，sections 为空。 */
export interface RecipeVersionChange {
  kind: 'added' | 'removed' | 'modified'
  title: string
  details: string[]
  before?: string
  after?: string
  code?: { language: string; added: number; removed: number; diff: string; truncated: boolean }
}
export interface RecipeVersionChanges {
  version: number
  base_version: number | null
  sections: { key: string; title: string; items: RecipeVersionChange[] }[]
}

export interface RecipeEditRequest {
  recipe_id: string
  version: number
  target: {
    kind: 'workflow' | 'input' | 'output' | 'step'
    aliases?: string[]
    name?: string
    source?: string
    sources?: string[]
    step_id?: number
    focus?: 'sql' | 'python' | 'formula' | 'logic' | 'name' // 只改这一步的 SQL / 脚本 / 公式 / 逻辑描述，或只改这个输入/输出文件的名字
  }
  operation: 'modify' | 'add' | 'remove' | 'replace'
}

export interface Verification {
  status: 'pass' | 'warn' | 'fail'
  match_rate: number
  summary: string
  informational?: boolean // 修订后的流程：和原人工样例的对比只作参考
}

export interface RecipeBrief {
  recipe_id: string
  version: number
  name: string
  description: string
  customer_id: string | null
  conversation_id: string | null
  inputs: string[]
  input_patterns: { alias: string; kind?: RecipeInputKind; file_pattern: string; description: string }[]
  outputs: string[]
  step_count: number
  steps: ({ id: number; name: string; formula: string; kind?: RecipeToolKind; formula_kind: string; description: string } & Partial<ScriptReference>)[]
  verification: Verification | null
  last_run: { run_id: string; status: string } | null
  created_by: string
  updated_at: string | null
  flow?: RecipeFlowData
  recipe?: RecipeJSON
  match?: string
}

export interface RecipeStepJSON {
  id: number
  name: string
  action: string
  formula: string
  kind?: RecipeToolKind
  formula_kind: 'builtin' | 'customer'
  params: Record<string, unknown>
  output: string
  description: string
  explanation: string
  confidence: number
  sql: string
  assertions: { type: string; params: Record<string, unknown>; severity: string }[]
  enabled: boolean
}

export interface RecipeJSON {
  id: string
  version: number
  name: string
  description: string
  customer_id: string | null
  inputs: {
    alias: string
    kind?: RecipeInputKind
    description: string
    file_pattern: string
    source_file?: string
    sheet: string | null
    expected_columns: string[]
    required_columns: string[]
    key_columns: string[]
  }[]
  field_mapping: Record<string, string[]>
  steps: RecipeStepJSON[]
  output_spec: { name: string; source: string; description: string; columns?: string[] | null; split_by?: string | null }[]
  validation_rules: { id: string; type: string; description: string; params: Record<string, unknown>; severity: string }[]
  metadata: Record<string, unknown>
  learned_from: Record<string, unknown>
  created_at: string
  updated_at: string
}

export interface CustomerCard {
  id: string
  name: string
  code: string
  mascot: string
  description: string
  excerpt: string
  file_count: number
  recipe_count: number
  conversation_count: number
  recipes: { recipe_id: string; name: string; version: number; steps: number }[]
  last_activity: string
  has_summary: boolean
}

export interface MemoryItem {
  id: number
  category: string
  category_label: string
  key: string
  value: string
  scope_label: string
  source: string
  recipe_id?: string | null
  execution_evidence?: { kind?: string; verified?: boolean }
  updated_at: string
}

export interface FieldMappingEntry {
  standard: string
  aliases: string[]
  source: 'ai' | 'human'
}

export interface CustomerWorkflow extends RecipeBrief {
  flow: RecipeFlowData
  recipe: RecipeJSON
  summary: string
  summary_by: 'ai' | 'human'
  summary_updated_at: string | null
  files: FileInfo[]
  output_files: FileInfo[]
  runs: RunDetail[]
  memories: MemoryItem[]
  field_mapping: Record<string, string[]>
  field_mapping_entries: FieldMappingEntry[]
}

export interface RunBrief {
  run_id: string
  kind: 'analysis' | 'modify' | 'replay' | 'create' | 'script'
  kind_label: string
  status: string
  status_label: string
  customer_id: string | null
  conversation_id: string | null
  recipe_id: string | null
  recipe_version: number | null
  request_text: string
  tool_sequence: string
  error: string
  summary: string
  output_file_id: string | null
  input_files?: { file_id: string; filename: string }[]
  duration_ms: number
  created_at: string
  finished_at: string | null
  verification: { status: string; overall_match_rate: number; summary: string } | null
}

export interface RunTimelineEntry {
  ts: string
  elapsed_ms: number
  kind: string
  level: 'info' | 'warning' | 'error'
  title: string
  detail?: Record<string, unknown>
}

export interface RunLiveStepProgress {
  step_id: number
  name: string
  phase?: 'running' | 'validating_outputs' | string
  elapsed_ms?: number
  output_file_count?: number
  rss_mb?: number
  done?: number
  total?: number
  filename?: string
  stdout_tail?: string
  stderr_tail?: string
}

export interface RunExecutionMeta {
  mode?: 'local_recorded' | 'ai_logic' | 'ai_repaired' | string
  used_ai?: boolean
  used_privacy_prep?: boolean
  repair_attempts?: number
  logic_steps?: number
  total_steps?: number
}

export interface RunLiveState {
  running: boolean
  job_id: string | null
  event_seq: number
  stage?: string
  stage_message?: string
  elapsed_ms?: number
  recipe_name?: string
  recipe_version?: number | null
  steps?: Partial<StepReport>[]
  inputs?: { alias: string; filename?: string; sheet?: string | null; rows?: number; columns?: number; warnings?: string[] }[]
  active_step_progress?: RunLiveStepProgress | null
  stage_timings?: Record<string, number>
  execution_meta?: RunExecutionMeta
  timeline?: RunTimelineEntry[]
}

export interface RunDetail extends RunBrief {
  recipe_name?: string
  customer_name?: string
  steps: StepReport[]
  validation: Record<string, unknown> & {
    checks?: ValidationCheck[]
    summary?: string
    status?: string
    files?: RecipeArtifact[]
    inputs?: { alias: string; kind?: string; filename?: string; sheet?: string | null; rows?: number; columns?: string[]; renames?: Record<string, string>; warnings?: string[]; file_id?: string }[]
    outputs?: { sheet: string; rows: number }[]
    timeline?: RunTimelineEntry[]
    stage_timings?: Record<string, number>
    execution_meta?: RunExecutionMeta
  }
  verification_detail: Record<string, unknown>
}

export interface CustomerDetail extends Omit<CustomerCard, 'recipes'> {
  primary_recipe_id: string | null
  summary: string
  summary_by: 'ai' | 'human' // ai：流程变化时自动更新；human：手动编辑过，不再自动覆盖
  summary_updated_at: string | null
  output_count: number
  files: FileInfo[]
  outputs: FileInfo[]
  recipes: CustomerWorkflow[]
  memories: MemoryItem[]
  field_mapping: Record<string, string[]>
  field_mapping_entries?: FieldMappingEntry[]
  formulas: CustomerFormula[]
  runs: RunBrief[]
  conversations: { id: string; title: string; mode: string; updated_at: string }[]
}

export interface FormulaParam {
  type: string
  required: boolean
  default: unknown
  desc: string
  values: unknown[] | null
  of?: string | null // column / columns 属于哪个表参数
  item_type?: string | null
  sample?: { file?: string; sheet?: string } | null // 表参数在生成公式时对应的参考数据，试运行默认放它
}

export interface FormulaInfo {
  id: string
  name: string
  category: string
  intent: string
  kind: 'builtin' | 'customer'
  kind_label: string
  version: number
  status: string
  params: Record<string, FormulaParam>
  sql: string | null
  example: Record<string, unknown> | null
  triggers?: string[]
  overrides_builtin?: boolean
  custom?: boolean // 内置公式里用户自己添加的（可以看 SQL）；false = 代码自带
  updated_at?: string | null
}

/** 公式被哪个流程的哪几步用到；problems 是这些步骤现在会遇到的问题（比如公式改了参数） */
export interface FormulaUsage {
  recipe_id: string
  name: string
  version: number
  status: string
  steps: { id: number; name: string }[]
  problems: string[]
}

export interface CustomerFormula extends FormulaInfo {
  status_label: string
  overrides_name: string | null // 同 id 覆盖了哪个内置公式
  used_by: FormulaUsage[]
  created_by: string
  updated_at: string | null
}

/** 建议整理成内置公式：多个流程里反复出现的同一段自定义 SQL */
export interface FormulaSuggestion {
  id: string
  name: string
  description: string
  count: number // 出现在几个流程里
  customers: string[]
  flows: string[]
  sql: string
  variants: { customer: string; flow: string; sql: string }[] // 不同客户 / 流程里的写法，让 AI 看出哪些部分会变
}

export interface FormulaGenerationResult {
  formula: Record<string, unknown>
  explanation: string
  warnings: string[]
  questions: string[]
}

/** 试运行的结果：failed 不是接口出错，stage 说明在哪一步出的问题 */
export interface FormulaTrialResult {
  status: 'success' | 'failed'
  stage?: 'definition' | 'data' | 'params' | 'run'
  error?: string
  sql?: string
  rows?: number
  columns?: { name: string; type: string }[]
  preview?: { total: number; rows: unknown[][]; columns: { name: string; type: string }[] }
  params?: Record<string, unknown>
  warnings?: string[]
  rows_in?: Record<string, number>
  duration_ms?: number
  inputs?: { table: string; source: 'file' | 'text'; filename: string; sheet: string; renamed: Record<string, string>; rows: number; columns: string[] }[]
}

export interface FormulaTrialInput {
  table: string
  file_id?: string
  sheet?: string
  text?: string
}

export interface TableBrief {
  name: string
  label: string
  filename?: string
  sheet?: string | null
  rows: number
  cols: number
  columns: string[]
  source: 'uploaded' | 'computed'
  role: 'input' | 'expected' | 'derived' | 'result'
  file_id?: string | null
  description?: string
  conversation_id?: string | null
  conversation_title?: string
  run_id?: string | null
  run_title?: string
  created_at?: string | null
  preview_only?: boolean
  preview?: unknown[][]
  snapshot_id?: string
}

export interface TablePage {
  name: string
  label: string
  total: number
  offset: number
  limit: number
  columns: { name: string; type: string }[]
  rows: unknown[][]
}

export interface ClearedTablesResult {
  tables: number
  run_tables: number
  snapshots: number
  total: number
  table_names: string[]
  snapshot_labels?: string[]
}

export interface ConversationBrief {
  id: string
  recipe_id?: string | null
  title: string
  mode: 'analyze' | 'modify' | 'create'
  mode_label: string
  customer: { id: string; name: string; mascot: string } | null
  created_at: string
  updated_at: string
  running?: boolean
}

export interface StoredMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  events: AgentEvent[]
  meta: Record<string, unknown>
  created_at: string
}

export interface ConversationDetail extends ConversationBrief {
  running_job: { id: string; message_id: number; event_seq?: number } | null
  execution?: {
    can_resume: boolean
    execution_id?: string
    assistant_message_id?: number | null
    status: ExecutionStatus
    resume_reason?: string
  }
  pending_steers?: RunSteer[]
  messages: StoredMessage[]
  tables: TableBrief[]
  files: FileInfo[]
  recipes: RecipeBrief[]
  runs: { run_id: string; kind: string; status: string; created_at: string }[]
}

export interface RunSteer {
  message_id: number
  content: string
  status: 'queued' | 'committed' | 'withdrawn'
  job_id: string
  execution_id?: string
}

export interface ValidationCheck {
  rule_id: string
  rule_type: string
  description: string
  status: 'pass' | 'warn' | 'fail' | 'info'
  severity: string
  expected?: unknown
  actual?: unknown
  message: string
}

export interface StepReport {
  step_id: number
  name: string
  formula: string
  kind?: RecipeToolKind
  formula_name: string
  formula_kind?: string
  description: string
  status: 'success' | 'warning' | 'repaired' | 'failed'
  output: string
  rows_in?: Record<string, number>
  rows_out?: number
  columns?: string[]
  metrics?: Record<string, unknown> & { match_rate?: number; matched_rows?: number; total_rows?: number }
  warnings?: string[]
  attempts?: { attempt: number; formula: string; error: string; explanation?: string }[]
  duration_ms: number
  preview?: { columns: string[]; rows: unknown[][]; total: number }
  sql?: string
  params?: Record<string, unknown>
  stdout?: string
  stderr?: string
  checks?: { message: string; ok: boolean }[]
  result?: Record<string, unknown>
  output_files?: RecipeArtifact[]
  error?: string
  instruction?: string
  generated_kind?: RecipeToolKind
  generated_formula?: string
  generated_explanation?: string
}

export interface VerifyReport {
  status: 'pass' | 'warn' | 'fail'
  overall_match_rate: number
  summary: string
  informational?: boolean
  details: string[]
  sheets: {
    sheet: string
    status: string
    match_rate: number
    messages: string[]
    mismatches?: { column: string; expected: unknown; actual: unknown; key?: unknown; row?: number }[]
  }[]
}

export interface DiffCard {
  output_sheet: string
  input_table: string
  rows: [number, number]
  cols: [number, number]
  added: string[]
  removed: string[]
  renamed: Record<string, string>
  highlights: string[]
}

export interface PlanStep {
  id: number
  description: string
}

/** Agent 事件（SSE），字段随 type 变化 */
export interface PublicOperationDetail {
  label: string
  items: string[]
  ordered?: boolean
}

export type ExecutionStatus = 'running' | 'completed' | 'incomplete' | 'waiting' | 'failed' | 'cancelled' | 'interrupted' | 'unknown'

/** 整次任务的状态；与一次模型调用或单个步骤结束分开保存。 */
export interface ExecutionState {
  status: ExecutionStatus
  /** 当前回复开始时的 Unix 时间戳（毫秒）；继续任务时重新开始。 */
  started_at?: number
  duration_ms?: number
  code?: string
  summary?: string
  finish_reason?: string | null
  last_step?: string | Record<string, unknown> | null
  model?: string
  iteration?: number
  iteration_limit?: number
  tool_calls_used?: number
  tool_calls_limit?: number
  [key: string]: unknown
}

export interface ModelCallEvent extends AgentEvent {
  type: 'model_call_start' | 'model_call_done'
  call_id: string
  model?: string
  iteration: number
  iteration_limit: number
  tool_calls_used: number
  tool_calls_limit: number
  status?: 'ok' | 'error' | 'cancelled'
  code?: string
  summary?: string
  finish_reason?: string | null
  duration_ms?: number
}

export interface ExecutionEvent extends AgentEvent, ExecutionState {
  type: 'execution_stop' | 'execution_status'
}

export interface AgentEvent {
  /** Whether the exact recipe definition used for this run was explicitly saved. */
  recipe_persisted?: boolean
  type: string
  details?: PublicOperationDetail[]
  [key: string]: any // eslint-disable-line @typescript-eslint/no-explicit-any
}

export interface DeliveryManifestEvent extends AgentEvent {
  type: 'delivery_manifest'
  candidate_file_ids: string[]
  final_file_ids: string[]
  replaced_file_ids?: string[]
  files?: FileInfo[]
  status: 'confirmed' | 'unverified' | 'incomplete'
  summary: string
}

// ---------------------------------------------------------------- 脱敏
export type PrivacyKind = 'phone' | 'landline' | 'email' | 'im' | 'address' | 'mixed' | 'custom'
export type PrivacyAction = 'tokenize' | 'address_detail' | 'cell_scan'
export type PrivacySource = 'rules' | 'model' | 'both' | 'manual'

export interface PrivacyColumn {
  name: string
  kind: PrivacyKind
  kind_label: string
  action: PrivacyAction
  action_label: string
  source: PrivacySource
  reason: string
  values: number
}

/** 设置页的脱敏设置：总开关 + 每条规则 */
/** 规则匹配逻辑的一项：regex 是正则、words 是关键词清单、text 是一句话 */
export interface PrivacyRuleLogicItem {
  label: string
  kind: 'regex' | 'words' | 'text'
  value: string | string[]
}

export interface PrivacyRuleLogicSection {
  title: string
  items: PrivacyRuleLogicItem[]
}

export interface PrivacyRuleSetting {
  id: string
  name: string
  enabled: boolean
  logic: PrivacyRuleLogicSection[]
}

export interface PrivacySettings {
  enabled: boolean
  rules: PrivacyRuleSetting[]
}

export interface PrivacySheet {
  sheet: string
  rows: number
  columns: PrivacyColumn[]
}

export interface PrivacyFile {
  file_id: string
  filename: string
  /** 沿用之前的识别结果 */
  cached?: boolean
  /** 识别发生在上传文件时（upload）还是用到它的那轮对话里（chat） */
  source?: 'upload' | 'chat' | null
  sheets: PrivacySheet[]
}

/** 文件列表里每个表格文件的脱敏状态：已识别 / 识别中 / 识别没有完成 / 还没识别 */
export interface PrivacyFileStatus {
  state: 'ready' | 'running' | 'failed' | 'none'
  /** 被保护的列数（只有 ready 才有） */
  columns: number
  mode: 'model_rules' | 'rules' | null
  model: string | null
  source: 'upload' | 'chat' | null
  updated_at: string | null
  error: string | null
}

/** 脱敏维护页里的一列：自动识别（规则 + 脱敏模型看列头和内容）加上用户手动改的结果 */
export interface PrivacyColumnState {
  name: string
  masked: boolean
  /** 用户手动选的：mask 脱敏 / keep 不脱敏；空 = 照自动识别 */
  choice: 'mask' | 'keep' | null
  /** 自动识别给出的类型（没识别出敏感内容为空） */
  auto_kind: string | null
  kind: string | null
  kind_label: string | null
  source: 'rules' | 'model' | 'both' | 'manual' | null
  reason: string | null
  /** 文件里真的换成令牌的格子数（原文件没法原地改的格式是 0） */
  tokens?: number
}

export interface PrivacyColumns {
  enabled: boolean
  file_id: string
  filename: string
  sheets: { sheet: string; rows: number; columns: PrivacyColumnState[] }[]
  /** 手动脱敏时可选的类型；enabled 为 false 的（对应规则在设置页里关了）不能选 */
  types: { id: 'phone' | 'address' | 'custom'; label: string; enabled: boolean }[]
}

export interface PrivacyColumnChange {
  sheet: string
  column: string
  choice: 'mask' | 'keep' | null
  kind?: 'phone' | 'address' | 'custom'
}

/** 每轮对话开始时的脱敏结果（privacy_report 事件）；blocked 表示没有完成，本轮没有任何数据发给 AI */
export interface PrivacyReport {
  status: 'ok' | 'blocked'
  mode: 'model_rules' | 'rules'
  model: string | null
  headline: string
  files: PrivacyFile[]
  totals: { files: number; columns: number; values: number }
  notes: string[]
  reason: string | null
}

export interface PrivacyFileState extends PrivacyFile {
  /** pending：正在识别；none：没有识别过（脱敏分析关着时上传的），面板里不列出 */
  status: 'ready' | 'pending' | 'failed' | 'none'
  /** 文件类别：input 输入、expected 期望结果、output 输出 */
  kind?: string
  updated_at: string | null
  error: string | null
}

export interface PrivacyEventItem {
  id: number
  time: string
  level: 'info' | 'warn' | 'error'
  kind: '识别' | '发送检查' | '还原' | '拦截' | '错误' | '导出' | '设置'
  text: string
  detail: Record<string, unknown> | null
}

/** 脱敏副本预览里的一列：被保护的列带类型和处理方式 */
export interface PrivacyCopyColumn {
  name: string
  protected: boolean
  kind_label: string | null
  action_label: string | null
}

/** 「AI 实际看到的样子」：被保护的格子已经是令牌 */
export interface PrivacyCopyPreview {
  filename: string
  sheets: { sheet: string; rows: number }[]
  sheet: string
  total: number
  offset: number
  limit: number
  columns: PrivacyCopyColumn[]
  rows: (string | number | null)[][]
}

/** 详情面板「脱敏」tab：当前会话的整体情况 */
/** 文件脱敏漏掉、在第 number 次发给 AI 前才补换掉的值（每个值只在第一次出现时列一次；只有令牌，不还原成原文） */
export interface PrivacySend {
  number: number
  time: string | null
  messages: number
  items: { token: string; value: string | null; kind: string; kind_label: string }[]
}

/** 第 number 条模型回复里，令牌换回原文的明细（value 是在本机还原出来的原文；known 为 false 是不认识的令牌） */
export interface PrivacyRestore {
  number: number
  time: string | null
  items: { token: string; value: string | null; known: boolean; kind: string; kind_label: string }[]
}

export interface PrivacyBlock {
  number: number
  time: string | null
  reason: string
  items: { token: string; value: string | null; kind: string; kind_label: string }[]
}

export interface PrivacyOverview {
  /** 脱敏开关（只管上传文件的分析和脱敏；关着时文件脱敏不展示，模型脱敏照常） */
  enabled?: boolean
  mode: 'model_rules' | 'rules'
  model: string | null
  model_configured: boolean
  /** sent_values：文件脱敏漏掉、在发给 AI 前才补换掉的不同值的个数 */
  totals: { files: number; columns: number; values: number; requests: number; blocked: number; sent_values?: number }
  files: PrivacyFileState[]
  events: PrivacyEventItem[]
}

export type LLMProviderId = 'deepseek' | 'qwen' | 'custom'

export interface LLMCapabilities {
  structured_output: 'auto' | 'json_schema' | 'json_object' | 'prompt'
  thinking_protocol: 'auto' | 'deepseek' | 'qwen' | 'none'
}

/** 模型协议选择；超时、重试、Token 上限、预算等运行参数在后端环境变量里，前端不展示 */
export interface LLMAdvancedConfig {
  capabilities: LLMCapabilities
}

export interface LLMConfigUpdate {
  provider_id: LLMProviderId
  enabled?: boolean
  api_key?: string
  base_url?: string
  model?: string
  thinking_enabled?: boolean
  capabilities?: Partial<LLMCapabilities>
}

export interface LLMProviderConfig extends LLMAdvancedConfig {
  id: LLMProviderId
  enabled: boolean
  name: string
  description: string
  base_url: string
  models: string[]
  thinking_models?: string[]
  thinking_model_aliases?: string[]
  configured: boolean
  api_key: string
  model: string
  thinking_supported: boolean
  thinking_enabled: boolean
}

export interface LLMConfig extends LLMAdvancedConfig {
  configured: boolean
  base_url: string
  model: string
  thinking_enabled: boolean
  thinking_supported: boolean
  key_hint: string
  default_model: string
  active_provider_id: LLMProviderId | null
  providers: LLMProviderConfig[]
}
