<script setup lang="ts">
import {
  ArrowLeft, ArrowRight, FolderUp, LoaderCircle, MessageSquarePlus, Pencil, Sparkles, Star, Trash2,
} from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { customerApi, recipeApi } from '@/api'
import { errorText } from '@/api/http'
import type { CustomerDetail } from '@/api/types'
import ConversationIcon from '@/components/brand/ConversationIcon.vue'
import CustomerDetailTabIcon from '@/components/brand/CustomerDetailTabIcon.vue'
import CustomerEmptyIllustration from '@/components/brand/CustomerEmptyIllustration.vue'
import Mascot from '@/components/brand/Mascot.vue'
import MascotLoader from '@/components/brand/MascotLoader.vue'
import BaseModal from '@/components/common/BaseModal.vue'
import CustomerFormDialog from '@/components/customer/CustomerFormDialog.vue'
import CustomerLogicSummary from '@/components/customer/CustomerLogicSummary.vue'
import LogicRecipeDialog from '@/components/customer/LogicRecipeDialog.vue'
import MemoryPanel from '@/components/customer/MemoryPanel.vue'
import RecipePanel from '@/components/customer/RecipePanel.vue'
import RunRecipeDialog from '@/components/customer/RunRecipeDialog.vue'
import WorkflowFiles from '@/components/customer/WorkflowFiles.vue'
import { timeAgo } from '@/composables/chatModel'
import { primaryFirst, workflowFiles } from '@/composables/customerWorkflow'
import { isDeliveredOutput } from '@/composables/deliveryFiles'
import { useConfirm } from '@/composables/useConfirm'
import { useFilePreview } from '@/composables/useFilePreview'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { useWorkspaceStore } from '@/stores/conversations'
import { useHomeDraftStore } from '@/stores/homeDraft'


const props = defineProps<{ id: string }>()
const route = useRoute()
const router = useRouter()
const toast = useToast()
const { confirmDelete } = useConfirm()
const auth = useAuthStore()
const store = useWorkspaceStore()
const homeDraft = useHomeDraftStore()

type Tab = 'logic' | 'recipes' | 'files' | 'memory'
const TABS: { key: Tab; label: string }[] = [
  { key: 'logic', label: '处理逻辑' },
  { key: 'recipes', label: '流程' },
  { key: 'files', label: '文件' },
  { key: 'memory', label: '记忆与字段' },
]
const initialTab = route.query.tab === 'runs' ? 'recipes' : route.query.tab
const tab = ref<Tab>(TABS.find((item) => item.key === initialTab)?.key ?? 'logic')
const customer = ref<CustomerDetail | null>(null)
const loading = ref(true)
const summarizing = ref(false)
const editing = ref(false)
const creatingLogic = ref(false)
const runDialog = ref<{ recipeId: string | null } | null>(null)
const runRecipe = computed(() => {
  const recipe = customer.value?.recipes.find((item) => item.recipe_id === runDialog.value?.recipeId) ?? null
  if (!recipe || !customer.value) return recipe
  return { ...recipe, files: workflowFiles([...recipe.files, ...customer.value.files]) }
})
const openFilePreview = useFilePreview()
const conversationsOpen = ref(false)
let loadVersion = 0
let active = true

async function load() {
  const customerId = props.id
  const version = ++loadVersion
  try {
    const result = await customerApi.get(customerId)
    if (!active || version !== loadVersion || props.id !== customerId) return
    customer.value = result
  } catch (err) {
    if (!active || version !== loadVersion) return
    toast.error(errorText(err))
    router.replace({ name: 'customers' })
  } finally {
    if (active && version === loadVersion) loading.value = false
  }
}
const syncOnReturn = () => {
  if (document.visibilityState === 'visible' && !loading.value && !editing.value && !runDialog.value) void load()
}
onMounted(() => {
  if (route.query.tab === 'runs') void router.replace({ query: { ...route.query, tab: 'recipes' } })
  void load()
  window.addEventListener('focus', syncOnReturn)
  document.addEventListener('visibilitychange', syncOnReturn)
})
onBeforeUnmount(() => {
  active = false
  loadVersion++
  window.removeEventListener('focus', syncOnReturn)
  document.removeEventListener('visibilitychange', syncOnReturn)
})
watch(() => props.id, () => {
  customer.value = null
  const nextTab = route.query.tab === 'runs' ? 'recipes' : route.query.tab
  tab.value = TABS.find((item) => item.key === nextTab)?.key ?? 'logic'
  runDialog.value = null
  editing.value = false
  conversationsOpen.value = false
  loading.value = true
  void load()
})
watch(() => route.query.tab, (next) => {
  const nextTab = next === 'runs' ? 'recipes' : next
  tab.value = TABS.find((item) => item.key === nextTab)?.key ?? 'logic'
})

const orderedRecipes = computed(() => primaryFirst(customer.value?.recipes ?? [], customer.value?.primary_recipe_id))
const primaryRecipe = computed(() => orderedRecipes.value[0] ?? null)
const fileCount = computed(() => workflowFiles([
  ...(customer.value?.files ?? []),
  ...(customer.value?.outputs ?? []).filter(isDeliveredOutput),
]).length)
const hasSummaryMaterial = computed(() => orderedRecipes.value.length > 0 || (customer.value?.files.length ?? 0) > 0)
const hasDisplaySummary = computed(() => Boolean(customer.value?.summary && (hasSummaryMaterial.value || customer.value.summary_by === 'human')))

function setTab(next: Tab) {
  tab.value = next
  void router.replace({ query: { ...route.query, tab: next } })
}

async function newChat() {
  const customerId = props.id
  if (auth.user) await homeDraft.hydrate(auth.user.id)
  if (!active || props.id !== customerId) return
  if (!store.customers.some((c) => c.id === customerId)) void store.refreshCustomers().catch(() => undefined)
  homeDraft.selectCustomer(customerId)
  await router.push({ name: 'home', query: { customer: customerId } })
}

async function regenerate() {
  if (summarizing.value) return
  const recipeId = primaryRecipe.value?.recipe_id
  const customerId = props.id
  summarizing.value = true
  try {
    const result = await customerApi.refreshSummary(customerId, recipeId)
    if (!active || props.id !== customerId || customer.value?.id !== customerId) return
    const updatedAt = new Date().toISOString()
    const recipe = customer.value.recipes.find((item) => item.recipe_id === recipeId)
    if (recipe) {
      Object.assign(recipe, { summary: result.summary, summary_by: 'ai', summary_updated_at: updatedAt })
    }
    if (primaryRecipe.value?.recipe_id === recipeId) {
      Object.assign(customer.value, { summary: result.summary, summary_by: 'ai', summary_updated_at: updatedAt })
    }
    toast.success(result.by_ai ? '处理说明已更新' : '已根据现有资料整理处理说明')
  } catch (err) {
    if (active && props.id === customerId) toast.error(errorText(err))
  } finally {
    summarizing.value = false
  }
}

async function removeCustomer() {
  if (!customer.value) return
  const customerId = props.id
  if (!await confirmDelete({
    title: '删除这个客户？',
    target: customer.value.name,
    description: '客户将被删除，已有会话及其文件会保留。此操作无法撤销。',
    confirmText: '删除客户',
    action: () => customerApi.remove(customerId),
  })) return
  try {
    if (homeDraft.customerId === customerId) {
      homeDraft.selectCustomer(null)
      homeDraft.resetInitializationIfEmpty()
    }
    await store.refreshCustomers()
    router.replace({ name: 'customers' })
  } catch (err) {
    toast.error(errorText(err))
  }
}

async function onEdited() {
  editing.value = false
  await Promise.all([load(), store.refreshCustomers()])
}

async function onLogicCreated() {
  creatingLogic.value = false
  await Promise.all([load(), store.refreshCustomers()])
}

const importingRecipe = ref(false)
async function importRecipePackage(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || importingRecipe.value) return
  if (!/\.zip$/i.test(file.name)) {
    toast.error('客户页仅支持导入「完整流程包（.zip）」')
    return
  }
  importingRecipe.value = true
  try {
    const result = await recipeApi.importPackage(props.id, file)
    if (!active) return
    const suffix = result.imported_files ? `（含 ${result.imported_files} 个样例文件）` : ''
    toast.success(`已导入流程「${result.recipe.name}」${suffix}`)
    await Promise.all([load(), store.refreshCustomers()])
    if (tab.value !== 'recipes') setTab('recipes')
  } catch (err) {
    if (active) toast.error(errorText(err))
  } finally {
    if (active) importingRecipe.value = false
  }
}
</script>

<template>
  <div class="h-full overflow-y-auto">
    <MascotLoader v-if="loading" size="lg" class="h-full" />
    <div v-else-if="customer" class="sheetmate-content-width mx-auto w-full px-6 pb-16 pt-6">
      <RouterLink :to="{ name: 'customers' }" class="btn-ink size-8 p-0 focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ink" title="返回全部客户" aria-label="返回全部客户"><ArrowLeft class="size-3.5" aria-hidden="true" /></RouterLink>

      <!-- 头部 -->
      <header class="mt-5 flex items-start gap-4 sm:gap-5">
        <div class="relative flex size-[84px] shrink-0 items-center justify-center overflow-hidden rounded-[24px] bg-paper sm:size-24 sm:rounded-[28px]">
          <Mascot :variant="customer.mascot" :size="100" :shadow="false" class="size-[88px] shrink-0 sm:size-[100px]" />
        </div>
        <div class="flex min-w-0 flex-1 flex-col sm:min-h-24 sm:justify-between">
          <div>
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <div class="flex min-w-0 flex-wrap items-baseline gap-x-2.5 gap-y-1">
                <h1 class="min-w-0 break-words text-2xl font-semibold leading-tight tracking-tight sm:text-[26px]">{{ customer.name }}</h1>
                <span v-if="customer.code" class="shrink-0 font-mono text-xs text-faint">{{ customer.code }}</span>
              </div>
              <div class="flex shrink-0 items-center gap-0.5">
                <button class="icon-btn size-7 shrink-0" title="编辑客户" @click="editing = true"><Pencil class="size-3.5" /></button>
                <label
                  class="icon-btn size-7 shrink-0 cursor-pointer"
                  :class="{ 'pointer-events-none opacity-45': importingRecipe }"
                  title="导入完整流程包（.zip）"
                  aria-label="导入完整流程包"
                >
                  <LoaderCircle v-if="importingRecipe" class="size-3.5 animate-spin" /><FolderUp v-else class="size-3.5" />
                  <input type="file" class="hidden" accept=".zip" :disabled="importingRecipe" @change="importRecipePackage" />
                </label>
                <button class="icon-btn size-7 shrink-0 hover:text-error" title="删除客户" aria-label="删除客户" @click="removeCustomer"><Trash2 class="size-3.5" /></button>
              </div>
            </div>
            <p v-if="customer.description" class="mt-1.5 text-sm leading-relaxed text-mute">{{ customer.description }}</p>
            <div class="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs leading-5 text-mute">
              <button
                type="button"
                class="rounded transition hover:text-ink hover:underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-ink"
                title="查看客户对话"
                aria-haspopup="dialog"
                :aria-expanded="conversationsOpen"
                @click="conversationsOpen = true"
              ><b class="font-medium text-ink">{{ customer.conversation_count }}</b> 个对话</button>
              <span>最近活动 {{ timeAgo(customer.last_activity) }}</span>
            </div>
          </div>
          <div class="mt-2.5 flex flex-wrap items-center gap-2 sm:mt-2">
            <button type="button" class="btn-ink h-8 gap-1.5 whitespace-nowrap px-3.5 py-0 text-xs" @click="newChat"><MessageSquarePlus class="size-3.5" />新建对话</button>
          </div>
        </div>
      </header>

      <!-- 标签 -->
      <nav class="mt-8 flex w-fit max-w-full items-center gap-1 overflow-x-auto rounded-full bg-paper/80 p-1.5 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" aria-label="客户详情">
        <button
          v-for="{ key, label } in TABS"
          :key="key"
          type="button"
          :aria-pressed="tab === key"
          class="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-2.5 py-2 text-sm transition-[background-color,color,box-shadow] duration-200 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ink/40 motion-reduce:transition-none"
          :class="tab === key ? 'bg-white font-medium text-ink shadow-[0_2px_8px_rgba(34,34,66,0.08)]' : 'text-mute hover:bg-white/60 hover:text-ink'"
          @click="setTab(key)"
        >
          <CustomerDetailTabIcon :name="key" class="size-5 shrink-0 transition-opacity duration-200 motion-reduce:transition-none" :class="tab === key ? 'opacity-100' : 'opacity-70'" />
          <span>{{ label }}</span>
          <span v-if="key === 'recipes'" class="rounded-full bg-black/[0.05] px-1.5 py-0.5 text-[11px] leading-none tabular-nums text-mute">{{ customer.recipes.length }}</span>
          <span v-else-if="key === 'files'" class="rounded-full bg-black/[0.05] px-1.5 py-0.5 text-[11px] leading-none tabular-nums text-mute">{{ fileCount }}</span>
        </button>
      </nav>

      <!-- 处理逻辑 -->
      <section v-if="tab === 'logic'" class="mt-6">
        <div class="mx-auto max-w-3xl">
          <h2 v-if="primaryRecipe" class="mb-3 break-words px-1 text-[16px] font-semibold leading-relaxed [text-wrap:balance]">{{ primaryRecipe.name }}</h2>
          <div class="rounded-[26px] bg-white px-6 py-4 shadow-[0_4px_24px_-8px_rgba(34,34,66,0.10),0_0_0_1px_rgba(34,34,66,0.035)] sm:px-9 sm:py-5">
            <div v-if="hasDisplaySummary" class="mb-3 flex items-center justify-between gap-3">
              <span v-if="customer.summary_updated_at" class="text-xs leading-5 text-faint">{{ customer.summary_by === 'human' ? '更新于' : '自动更新于' }} {{ timeAgo(customer.summary_updated_at) }}</span>
              <button v-if="hasSummaryMaterial" type="button" class="btn-text -mr-2 ml-auto shrink-0 px-2 py-1 text-xs leading-5" :disabled="summarizing" @click="regenerate">
                <LoaderCircle v-if="summarizing" class="size-3.5 animate-spin" /><Sparkles v-else class="size-3.5" />重新总结
              </button>
            </div>
            <CustomerLogicSummary v-if="hasDisplaySummary" :source="customer.summary" />
            <div v-else class="flex flex-col items-center py-10 text-center">
              <CustomerEmptyIllustration kind="logic" />
              <p class="mt-3 text-sm text-faint">还没有处理逻辑说明</p>
              <button v-if="hasSummaryMaterial" class="btn-line mt-4" :disabled="summarizing" @click="regenerate">
                <LoaderCircle v-if="summarizing" class="size-4 animate-spin" /><Sparkles v-else class="size-4" />让 AI 总结
              </button>
            </div>
          </div>
        </div>
      </section>

      <!-- 流程 -->
      <section v-else-if="tab === 'recipes'" class="mt-6 space-y-5">
        <div v-if="customer.recipes.length" class="flex justify-end">
          <button type="button" class="btn-line h-8 gap-1.5 px-3.5 py-0 text-xs" @click="creatingLogic = true">
            <Sparkles class="size-3.5 text-[#6265DC]" />新建逻辑流程
          </button>
        </div>
        <RecipePanel
          v-for="recipe in orderedRecipes"
          :key="`${customer.id}:${recipe.recipe_id}`"
          :recipe="recipe"
          :customer-id="customer.id"
          :files="workflowFiles([...recipe.files, ...recipe.output_files])"
          :primary="recipe.recipe_id === primaryRecipe?.recipe_id"
          @run="(id) => (runDialog = { recipeId: id })"
          @changed="load"
        />
        <div v-if="!customer.recipes.length" class="flex flex-col items-center rounded-[24px] bg-white px-6 py-12 text-center shadow-[0_4px_24px_-8px_rgba(34,34,66,0.10),0_0_0_1px_rgba(34,34,66,0.035)]">
          <CustomerEmptyIllustration kind="recipes" />
          <p class="mt-3 text-sm text-faint">还没有流程</p>
          <div class="mt-4 flex flex-wrap items-center justify-center gap-2.5">
            <button type="button" class="btn-ink h-9 gap-1.5 px-4 py-0 text-xs" @click="creatingLogic = true">
              <Sparkles class="size-3.5" />新建逻辑流程
            </button>
            <label class="btn-line h-9 cursor-pointer gap-1.5 px-4 py-0 text-xs" :class="{ 'pointer-events-none opacity-45': importingRecipe }" title="仅支持导入完整流程包（.zip）">
              <LoaderCircle v-if="importingRecipe" class="size-3.5 animate-spin" /><FolderUp v-else class="size-3.5" />
              <span>{{ importingRecipe ? '导入中…' : '导入完整流程包' }}</span>
              <input type="file" class="hidden" accept=".zip" :disabled="importingRecipe" @change="importRecipePackage" />
            </label>
          </div>
        </div>
      </section>

      <!-- 文件：与绑定该客户的聊天工作区「文件」Tab 保持完全一致 -->
      <section v-else-if="tab === 'files'" class="mt-6">
        <WorkflowFiles :key="customer.id" :customer-id="customer.id" :files="customer.files" :outputs="customer.outputs" :refresh="load" @preview="openFilePreview" />
      </section>

      <!-- 记忆 -->
      <section v-else-if="tab === 'memory'" class="mt-6">
        <div class="space-y-8">
          <section v-for="recipe in orderedRecipes" :key="`${customer.id}:${recipe.recipe_id}`" class="space-y-3">
            <header class="flex items-center gap-2 px-1">
              <h2 class="min-w-0 break-words text-[16px] font-semibold leading-relaxed">{{ recipe.name }}</h2>
              <span v-if="recipe.recipe_id === primaryRecipe?.recipe_id" class="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full bg-[#6265DC]/8 px-2 py-1 text-[10px] text-[#6265DC]"><Star class="size-3 fill-current" />主流程</span>
            </header>
            <MemoryPanel :customer-id="customer.id" :recipe-id="recipe.recipe_id" :memories="recipe.memories" :mapping="recipe.field_mapping" :mapping-entries="recipe.field_mapping_entries" :refresh="load" />
          </section>
          <MemoryPanel v-if="!orderedRecipes.length" :key="customer.id" :customer-id="customer.id" :memories="customer.memories" :mapping="customer.field_mapping" :mapping-entries="customer.field_mapping_entries ?? []" :refresh="load" />
        </div>
      </section>
    </div>

    <BaseModal v-if="conversationsOpen && customer" :title="`${customer.name}的对话`" width="max-w-xl" @close="conversationsOpen = false">
      <div v-if="customer.conversations.length" class="space-y-1">
        <RouterLink
          v-for="c in customer.conversations"
          :key="c.id"
          :to="{ name: 'chat', params: { id: c.id } }"
          class="group flex items-center gap-3 rounded-xl px-3 py-3 text-sm transition hover:bg-paper focus-visible:outline-2 focus-visible:outline-ink"
          @click="conversationsOpen = false"
        >
          <ConversationIcon class="size-4 shrink-0 text-mute/80 transition-colors group-hover:text-ink" />
          <span class="min-w-0 flex-1 truncate">{{ c.title || '新对话' }}</span>
          <span class="shrink-0 text-xs text-faint">{{ timeAgo(c.updated_at) }}</span>
          <ArrowRight class="size-4 shrink-0 text-faint transition group-hover:text-ink" />
        </RouterLink>
      </div>
      <p v-else class="py-10 text-center text-sm text-faint">还没有对话</p>
    </BaseModal>
    <CustomerFormDialog v-if="editing && customer" :customer="customer" @close="editing = false" @saved="onEdited" />
    <LogicRecipeDialog
      v-if="creatingLogic && customer"
      :customer-id="customer.id"
      @close="creatingLogic = false"
      @saved="onLogicCreated"
    />
    <RunRecipeDialog
      v-if="runRecipe && customer"
      :key="runRecipe.recipe_id"
      :customer-id="customer.id"
      :recipe="runRecipe"
      @close="runDialog = null"
      @done="load"
    />
  </div>
</template>
