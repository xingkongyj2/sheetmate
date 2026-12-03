<script setup lang="ts">
/**
 * 新建「逻辑描述」类型流程：不写死公式或脚本，只保存清晰的处理描述、输入定义与输出文件规则，
 * 每次用新文件执行时由 AI 按当次真实输入灵活生成并执行处理逻辑。
 */
import { LoaderCircle, Plus, Sparkles, Trash2 } from '@lucide/vue'
import { ref } from 'vue'

import { recipeApi } from '@/api'
import { errorText } from '@/api/http'
import BaseModal from '@/components/common/BaseModal.vue'
import { useToast } from '@/composables/useToast'

const props = defineProps<{ customerId: string }>()
const emit = defineEmits<{ close: []; saved: [recipeId: string] }>()
const toast = useToast()

interface DraftInput {
  alias: string
  file_pattern: string
  description: string
}

const name = ref('')
const instruction = ref('')
const inputs = ref<DraftInput[]>([
  { alias: '原始文件', file_pattern: '*', description: '每月待处理的原始表格文件' },
])
const outputMode = ref<'dynamic' | 'fixed' | 'free'>('dynamic')
const dynamicName = ref('按数据动态输出文件')
const dynamicPattern = ref('*.xlsx')
const dynamicExtensions = ref('.xlsx')
const dynamicMinCount = ref<number>(1)
const dynamicMaxCount = ref<string>('')
const dynamicDesc = ref('随每月输入数据生成个数和文件名不固定的结果文件')
const fixedNames = ref('月度汇总.xlsx')
const saving = ref(false)
const error = ref('')

function addInput() {
  inputs.value.push({ alias: `输入文件_${inputs.value.length + 1}`, file_pattern: '*', description: '' })
}
function removeInput(index: number) {
  if (inputs.value.length <= 1) return
  inputs.value.splice(index, 1)
}

async function submit() {
  if (saving.value) return
  error.value = ''
  const cleanName = name.value.trim()
  const cleanInstruction = instruction.value.trim()
  if (!cleanName) { error.value = '请填写流程名称'; return }
  if (!cleanInstruction) { error.value = '请填写处理逻辑描述'; return }

  const cleanInputs = inputs.value
    .map((item, idx) => ({
      alias: item.alias.trim() || `输入文件_${idx + 1}`,
      kind: 'file' as const,
      file_pattern: item.file_pattern.trim() || '*',
      description: item.description.trim() || `待处理的「${item.alias.trim() || `输入文件_${idx + 1}`}」`,
    }))

  const rules: Record<string, unknown>[] = []
  if (outputMode.value === 'fixed') {
    const list = fixedNames.value.split(/[\n,，]+/).map((s) => s.trim()).filter(Boolean)
    if (!list.length) { error.value = '固定输出模式请至少填写一个文件名'; return }
    for (const filename of list) {
      rules.push({ mode: 'fixed', name: filename, min_count: 1, max_count: 1 })
    }
  } else if (outputMode.value === 'dynamic') {
    const minCount = Math.max(0, Number(dynamicMinCount.value) || 0)
    const maxRaw = dynamicMaxCount.value.trim()
    const maxCount = maxRaw === '' ? null : Math.max(0, Number(maxRaw))
    if (maxCount !== null && (Number.isNaN(maxCount) || maxCount < minCount)) {
      error.value = '最多文件数必须大于等于最少文件数（留空表示不限）'
      return
    }
    const extensions = dynamicExtensions.value.split(/[\s,，;；/]+/).map((s) => s.trim()).filter(Boolean)
    rules.push({
      mode: 'dynamic',
      name: dynamicName.value.trim() || '动态输出文件',
      pattern: dynamicPattern.value.trim() || '*',
      extensions,
      min_count: minCount,
      max_count: maxCount,
      description: dynamicDesc.value.trim(),
    })
  } else {
    rules.push({
      mode: 'dynamic',
      name: '按描述灵活输出',
      pattern: '*',
      extensions: [],
      min_count: 0,
      max_count: null,
      description: '不限制输出文件个数与命名，按当次逻辑描述生成结果',
    })
  }

  saving.value = true
  try {
    const result = await recipeApi.createLogic(props.customerId, {
      name: cleanName,
      instruction: cleanInstruction,
      inputs: cleanInputs,
      output_file_rules: rules,
    })
    toast.success(`已创建逻辑描述流程「${result.recipe.name}」`)
    emit('saved', result.recipe.recipe_id)
  } catch (err) {
    error.value = errorText(err)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <BaseModal title="新建逻辑描述流程" width="max-w-2xl" @close="emit('close')">
    <form id="logic-recipe-form" class="space-y-5 text-sm" @submit.prevent="submit">
      <div class="flex items-start gap-2.5 rounded-xl bg-[#6265DC]/[0.06] px-3.5 py-2.5 text-xs leading-5 text-[#3c3e78]">
        <Sparkles class="mt-0.5 size-4 shrink-0 text-[#6265DC]" />
        <span>逻辑描述流程不写死公式或脚本代码，而是保存一段清晰的处理描述。每次用新文件执行时，系统会结合当次真实表结构与规则现场生成处理逻辑并校验交付。</span>
      </div>

      <label class="block space-y-1.5">
        <span class="text-xs font-medium text-ink">流程名称</span>
        <input v-model="name" class="input w-full rounded-xl" maxlength="30" placeholder="例如：月度门店子卡拆分" autofocus />
      </label>

      <div class="space-y-2">
        <div class="flex items-center justify-between">
          <span class="text-xs font-medium text-ink">输入文件</span>
          <button type="button" class="btn-text h-7 px-2 py-0 text-xs" @click="addInput"><Plus class="size-3.5" />新增输入</button>
        </div>
        <div class="space-y-2">
          <div v-for="(item, idx) in inputs" :key="idx" class="grid grid-cols-1 gap-2 rounded-xl border border-line bg-paper/45 p-2.5 sm:grid-cols-[1fr_1fr_1.4fr_auto]">
            <input v-model="item.alias" class="input rounded-lg bg-white text-xs" placeholder="输入名称（如：主台账）" />
            <input v-model="item.file_pattern" class="input rounded-lg bg-white text-xs" placeholder="文件名规则（如：台账*）" />
            <input v-model="item.description" class="input rounded-lg bg-white text-xs" placeholder="用途说明（可选）" />
            <button type="button" class="icon-btn size-8 self-center text-mute hover:text-error" :disabled="inputs.length <= 1" title="移除输入" @click="removeInput(idx)">
              <Trash2 class="size-3.5" />
            </button>
          </div>
        </div>
      </div>

      <label class="block space-y-1.5">
        <span class="text-xs font-medium text-ink">处理逻辑描述</span>
        <textarea
          v-model="instruction"
          rows="6"
          class="input w-full resize-y rounded-xl leading-6"
          placeholder="把业务规则用自然语言写清楚，例如：&#10;1. 读取主台账明细表，剔除状态为“作废”的记录；&#10;2. 按“卡号”分组，每张卡独立生成一张 Excel 子卡，文件名用卡号命名；&#10;3. 核对所有子卡金额之和与主表有效金额完全一致（差异为 0）。"
        />
      </label>

      <div class="space-y-2.5">
        <span class="block text-xs font-medium text-ink">输出结果校验规则</span>
        <div class="grid grid-cols-3 gap-2 text-xs">
          <button type="button" class="rounded-xl border px-3 py-2 font-medium transition" :class="outputMode === 'dynamic' ? 'border-ink bg-ink text-white' : 'border-line bg-white text-mute hover:text-ink'" @click="outputMode = 'dynamic'">动态规则（个数/文件名不固定）</button>
          <button type="button" class="rounded-xl border px-3 py-2 font-medium transition" :class="outputMode === 'fixed' ? 'border-ink bg-ink text-white' : 'border-line bg-white text-mute hover:text-ink'" @click="outputMode = 'fixed'">固定文件名与个数</button>
          <button type="button" class="rounded-xl border px-3 py-2 font-medium transition" :class="outputMode === 'free' ? 'border-ink bg-ink text-white' : 'border-line bg-white text-mute hover:text-ink'" @click="outputMode = 'free'">不限制（自由输出）</button>
        </div>

        <div v-if="outputMode === 'dynamic'" class="space-y-2.5 rounded-xl border border-line bg-paper/45 p-3 text-xs">
          <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <label class="block space-y-1">
              <span class="text-mute">规则名称</span>
              <input v-model="dynamicName" class="input w-full rounded-lg bg-white text-xs" placeholder="如：各子卡明细" />
            </label>
            <label class="block space-y-1">
              <span class="text-mute">文件名通配规则</span>
              <input v-model="dynamicPattern" class="input w-full rounded-lg bg-white text-xs" placeholder="* 或 *.xlsx 或 子卡_*.xlsx" />
            </label>
          </div>
          <div class="grid grid-cols-3 gap-2.5">
            <label class="block space-y-1">
              <span class="text-mute">允许格式（留空不限）</span>
              <input v-model="dynamicExtensions" class="input w-full rounded-lg bg-white text-xs" placeholder=".xlsx, .csv, .zip" />
            </label>
            <label class="block space-y-1">
              <span class="text-mute">最少个数</span>
              <input v-model.number="dynamicMinCount" type="number" min="0" class="input w-full rounded-lg bg-white text-xs" />
            </label>
            <label class="block space-y-1">
              <span class="text-mute">最多个数（留空不限）</span>
              <input v-model="dynamicMaxCount" type="number" min="0" class="input w-full rounded-lg bg-white text-xs" placeholder="不限" />
            </label>
          </div>
          <label class="block space-y-1">
            <span class="text-mute">规则说明（可选）</span>
            <input v-model="dynamicDesc" class="input w-full rounded-lg bg-white text-xs" placeholder="例如：按每月实际有效数据动态拆分" />
          </label>
        </div>

        <div v-else-if="outputMode === 'fixed'" class="rounded-xl border border-line bg-paper/45 p-3 text-xs">
          <label class="block space-y-1">
            <span class="text-mute">期望生成的固定文件名（多个用逗号或换行分隔）</span>
            <textarea v-model="fixedNames" rows="2" class="input w-full rounded-lg bg-white text-xs" placeholder="月度汇总.xlsx&#10;异常明细.xlsx" />
          </label>
        </div>

        <p v-else class="rounded-xl border border-line bg-paper/45 px-3 py-2.5 text-xs text-mute">
          不校验具体文件名和文件个数，只要处理逻辑正常完成即通过校验。
        </p>
      </div>

      <p v-if="error" class="rounded-xl bg-error/5 px-3 py-2 text-xs text-error" role="alert">{{ error }}</p>
    </form>

    <template #footer>
      <button type="button" class="btn-line" :disabled="saving" @click="emit('close')">取消</button>
      <button type="submit" form="logic-recipe-form" class="btn-ink gap-1.5" :disabled="saving">
        <LoaderCircle v-if="saving" class="size-4 animate-spin" /><Sparkles v-else class="size-4" />创建流程
      </button>
    </template>
  </BaseModal>
</template>
