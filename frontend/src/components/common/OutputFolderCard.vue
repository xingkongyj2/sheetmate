<script setup lang="ts">
/**
 * 多输出文件汇聚文件夹组件：输出文件 > 3 个时以文件夹形式收起展示，点击可打开浏览、搜索、预览与单文件下载，
 * 支持一键打包下载（后端自动还原脱敏令牌并压缩为 .zip）以及按需删除文件夹或单文件。
 */
import {
  ChevronRight,
  Download,
  Eye,
  FileArchive,
  Folder,
  FolderOpen,
  LoaderCircle,
  Search,
  Sheet,
  Trash2,
  X,
} from '@lucide/vue'
import { computed, ref } from 'vue'

import { fileApi } from '@/api'
import { errorText } from '@/api/http'
import PrivacyStatusIcon from '@/components/chat/PrivacyStatusIcon.vue'
import { timeAgo } from '@/composables/chatModel'
import { isArchiveFile } from '@/composables/filePresentation'
import { usePrivacyStatus } from '@/composables/usePrivacyStatus'
import { useToast } from '@/composables/useToast'

export interface OutputFolderFile {
  file_id: string
  filename: string
  download_url?: string
  created_at?: string | null
  size?: number
  kind?: 'input' | 'expected' | 'output'
  kind_label?: string
  archive?: boolean
  entry_count?: number
  sheets?: { sheet: string; rows?: number }[]
}

const props = withDefaults(defineProps<{
  name: string
  files: OutputFolderFile[]
  subtitle?: string
  createdAt?: string | null
  badge?: string
  variant?: 'row' | 'card' | 'compact'
  defaultOpen?: boolean
  zipFilename?: string
  removable?: boolean
  showPrivacy?: boolean
  conversationId?: string
  openingFileId?: string | null
  elevatedPrivacy?: boolean
}>(), {
  subtitle: '',
  createdAt: null,
  badge: '',
  variant: 'card',
  defaultOpen: false,
  zipFilename: '',
  removable: false,
  showPrivacy: false,
  conversationId: undefined,
  openingFileId: null,
  elevatedPrivacy: false,
})

const emit = defineEmits<{
  preview: [file: OutputFolderFile]
  removeFile: [file: OutputFolderFile]
  removeFolder: [files: OutputFolderFile[]]
}>()

const toast = useToast()
const opened = ref(props.defaultOpen)
const query = ref('')
const zipping = ref(false)

// 懒加载脱敏状态：仅当开启 showPrivacy 且文件夹展开时才请求（避免未展开就对上百个文件发起查询）
const privacy = usePrivacyStatus(() =>
  props.showPrivacy && opened.value ? props.files.map((file) => file.file_id) : [],
)

const filteredFiles = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return props.files
  return props.files.filter((file) => file.filename.toLowerCase().includes(q))
})

const previewHint = computed(() => {
  if (props.subtitle) return props.subtitle
  const first = props.files[0]?.filename
  if (!first) return ''
  return props.files.length > 1 ? `含 ${first} 等 ${props.files.length} 个文件` : first
})

const resolvedZipName = computed(() => {
  if (props.zipFilename) return props.zipFilename
  const safeBase = props.name.replace(/[\\/:*?"<>|]+/g, '_').trim() || '输出结果'
  return `${safeBase}_${props.files.length}个文件.zip`
})

function toggle() {
  opened.value = !opened.value
  if (!opened.value) query.value = ''
}

function downloadHref(file: OutputFolderFile): string {
  return file.download_url || fileApi.downloadUrl(file.file_id)
}

async function downloadZip() {
  if (zipping.value || !props.files.length) return
  zipping.value = true
  try {
    await fileApi.downloadZip(
      props.files.map((file) => file.file_id),
      resolvedZipName.value,
    )
  } catch (err) {
    toast.error(errorText(err))
  } finally {
    zipping.value = false
  }
}
</script>

<template>
  <div
    class="output-folder min-w-0"
    :class="{
      'output-folder--row': variant === 'row',
      'output-folder--card': variant === 'card',
      'output-folder--compact': variant === 'compact',
      'is-open': opened,
    }"
    data-testid="output-folder"
  >
    <!-- 文件夹行/头部：点击展开或收起 -->
    <div class="output-folder-head group flex items-center gap-2.5">
      <button
        type="button"
        class="flex min-w-0 flex-1 items-center gap-2.5 rounded-lg text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40"
        :aria-expanded="opened"
        :title="opened ? `收起文件夹「${name}」` : `打开文件夹「${name}」（共 ${files.length} 个文件）`"
        @click="toggle"
      >
        <span class="output-folder-icon flex shrink-0 items-center justify-center rounded-lg" :class="variant === 'compact' ? 'size-7' : 'size-8'">
          <FolderOpen v-if="opened" class="size-4" aria-hidden="true" />
          <Folder v-else class="size-4" aria-hidden="true" />
        </span>
        <span class="min-w-0 flex-1">
          <span class="flex min-w-0 items-center gap-1.5">
            <span class="truncate font-semibold text-ink" :class="variant === 'compact' ? 'text-[13px]' : 'text-sm'">{{ name }}</span>
            <span class="output-folder-count shrink-0 rounded-full bg-black/[0.055] px-2 py-0.5 text-[11px] font-medium leading-none tabular-nums text-mute">{{ files.length }} 个文件</span>
            <span v-if="badge" class="tag shrink-0 whitespace-nowrap">{{ badge }}</span>
          </span>
          <span v-if="!opened && previewHint" class="mt-0.5 block truncate text-xs text-faint" :title="previewHint">{{ previewHint }}</span>
        </span>
        <ChevronRight class="size-4 shrink-0 text-faint transition-transform duration-150 group-hover:text-ink" :class="{ 'rotate-90 text-ink': opened }" aria-hidden="true" />
      </button>

      <span v-if="createdAt && variant === 'row'" class="hidden shrink-0 text-xs tabular-nums text-faint sm:inline">{{ timeAgo(createdAt) }}</span>

      <div class="flex shrink-0 items-center gap-1">
        <button
          v-if="variant === 'card'"
          type="button"
          class="btn-ink h-7 gap-1 rounded-lg px-2.5 py-0 text-xs"
          :disabled="zipping"
          :title="`打包下载「${name}」（自动还原敏感数据并压缩为 .zip）`"
          :aria-label="`打包下载 ${name}`"
          @click.stop="downloadZip"
        >
          <LoaderCircle v-if="zipping" class="size-3.5 animate-spin" />
          <Download v-else class="size-3.5" />
          <span>{{ zipping ? '打包中…' : '打包下载' }}</span>
        </button>
        <button
          v-else
          type="button"
          class="icon-btn hover:!bg-white"
          :class="variant === 'compact' ? 'size-7' : ''"
          :disabled="zipping"
          :title="`打包下载全部 ${files.length} 个文件 (.zip)`"
          :aria-label="`打包下载 ${name} 全部 ${files.length} 个文件`"
          @click.stop="downloadZip"
        >
          <LoaderCircle v-if="zipping" class="size-4 animate-spin" />
          <Download v-else class="size-4" />
        </button>

        <button
          v-if="removable"
          type="button"
          class="icon-btn hover:!bg-white hover:text-error"
          :class="variant === 'compact' ? 'size-7' : ''"
          :title="`删除文件夹内全部 ${files.length} 个文件`"
          :aria-label="`删除文件夹 ${name}`"
          @click.stop="emit('removeFolder', files)"
        >
          <Trash2 class="size-4" />
        </button>
      </div>
    </div>

    <!-- 打开后的文件夹内容 -->
    <div v-if="opened" class="output-folder-body" data-testid="output-folder-body">
      <div v-if="files.length > 3" class="output-folder-toolbar">
        <label class="output-folder-search group/search">
          <Search class="size-3.5 shrink-0 text-faint transition-colors group-focus-within/search:text-ink/70" aria-hidden="true" />
          <input
            v-model="query"
            type="text"
            class="min-w-0 flex-1 bg-transparent text-xs text-ink outline-none placeholder:text-faint"
            :placeholder="`搜索 ${files.length} 个文件…`"
            :aria-label="`筛选 ${name} 内的文件`"
            @keydown.esc.stop="query = ''"
          />
          <span
            v-if="query.trim()"
            class="shrink-0 rounded-md px-1.5 py-0.5 text-[11px] font-medium leading-none tabular-nums"
            :class="filteredFiles.length ? 'bg-black/[0.05] text-mute' : 'bg-error/10 text-error'"
          >{{ filteredFiles.length }}/{{ files.length }}</span>
          <button
            v-if="query"
            type="button"
            class="flex size-5 shrink-0 items-center justify-center rounded-md text-faint transition hover:bg-black/[0.06] hover:text-ink"
            title="清空搜索"
            aria-label="清空筛选"
            @click.prevent="query = ''"
          >
            <X class="size-3" />
          </button>
        </label>
      </div>

      <ul v-if="filteredFiles.length" class="output-folder-list max-h-[360px] divide-y divide-[#f2f1ee] overflow-y-auto" role="list">
        <li
          v-for="file in filteredFiles"
          :key="file.file_id"
          class="group/item flex items-center gap-2.5 rounded-lg px-2 py-2 text-sm transition hover:bg-paper/80"
        >
          <a
            v-if="isArchiveFile(file)"
            :href="downloadHref(file)"
            class="flex min-w-0 flex-1 items-center gap-2 rounded text-left underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40"
            :title="file.filename"
          >
            <FileArchive class="size-4 shrink-0 text-[#4a4743]" aria-hidden="true" />
            <span class="truncate font-medium text-ink" :class="variant === 'compact' ? 'text-[12.5px]' : 'text-[13px]'">{{ file.filename }}</span>
            <span v-if="file.entry_count != null" class="tag shrink-0">含 {{ file.entry_count }} 个</span>
          </a>
          <button
            v-else
            type="button"
            class="flex min-w-0 flex-1 items-center gap-2 rounded text-left underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink/40"
            :title="`查看 ${file.filename}`"
            :disabled="!!openingFileId"
            @click="emit('preview', file)"
          >
            <Sheet class="size-4 shrink-0 text-[#4a4743]" aria-hidden="true" />
            <span class="truncate font-medium text-ink" :class="variant === 'compact' ? 'text-[12.5px]' : 'text-[13px]'">{{ file.filename }}</span>
          </button>

          <div class="flex shrink-0 items-center gap-0.5">
            <PrivacyStatusIcon
              v-if="showPrivacy"
              :status="privacy[file.file_id]"
              :file="file"
              :conversation-id="conversationId"
              :elevated="elevatedPrivacy"
              class="size-7"
            />
            <button
              v-if="!isArchiveFile(file)"
              type="button"
              class="icon-btn size-7 hover:!bg-white"
              :disabled="!!openingFileId"
              title="查看"
              :aria-label="`查看 ${file.filename}`"
              @click="emit('preview', file)"
            >
              <LoaderCircle v-if="openingFileId === file.file_id" class="size-3.5 animate-spin" />
              <Eye v-else class="size-3.5" />
            </button>
            <a
              :href="downloadHref(file)"
              class="icon-btn size-7 hover:!bg-white"
              title="下载"
              :aria-label="`下载 ${file.filename}`"
            >
              <Download class="size-3.5" />
            </a>
            <button
              v-if="removable"
              type="button"
              class="icon-btn size-7 hover:!bg-white hover:text-error"
              title="删除"
              :aria-label="`删除 ${file.filename}`"
              @click="emit('removeFile', file)"
            >
              <Trash2 class="size-3.5" />
            </button>
          </div>
        </li>
      </ul>
      <div v-else class="flex flex-col items-center gap-1.5 py-6 text-center">
        <p class="text-xs text-faint">没有找到匹配「{{ query.trim() }}」的文件</p>
        <button type="button" class="text-xs font-medium text-mute underline-offset-4 transition hover:text-ink hover:underline" @click="query = ''">清空搜索</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.output-folder-icon {
  background: #fff5db;
  color: #b57400;
  transition: background-color 150ms ease, color 150ms ease;
}
.output-folder.is-open .output-folder-icon {
  background: #ffebc0;
  color: #9a6000;
}

/* row 风格：客户详情页 WorkflowFiles 内的文件夹行 */
.output-folder--row {
  margin-inline: -0.5rem;
  border-radius: 14px;
  transition: background-color 150ms ease, border-color 150ms ease;
}
.output-folder--row .output-folder-head {
  border-radius: 12px;
  padding: 0.625rem 0.625rem;
}
.output-folder--row:not(.is-open) .output-folder-head:hover {
  background: var(--color-paper);
}
.output-folder--row.is-open {
  margin-block: 0.25rem;
  border: 1px solid var(--color-line);
  background: #fff;
}
.output-folder--row.is-open .output-folder-head {
  border-bottom: 1px solid #f0f0f4;
  border-radius: 14px 14px 0 0;
  background: color-mix(in srgb, var(--color-paper) 55%, #fff);
}
.output-folder--row .output-folder-body {
  padding: 0.5rem 0.625rem 0.625rem;
}
.output-folder--row .output-folder-toolbar {
  margin-bottom: 0.5rem;
}

.output-folder-search {
  display: flex;
  height: 32px;
  width: 100%;
  min-width: 0;
  cursor: text;
  align-items: center;
  gap: 0.5rem;
  border: 1px solid color-mix(in srgb, var(--color-line) 90%, transparent);
  border-radius: 10px;
  background: color-mix(in srgb, var(--color-paper) 75%, #fff);
  padding: 0 0.5rem 0 0.625rem;
  transition: background-color 150ms ease, border-color 150ms ease, box-shadow 150ms ease;
}
.output-folder-search:hover {
  border-color: color-mix(in srgb, var(--color-ink) 18%, transparent);
  background: color-mix(in srgb, var(--color-paper) 55%, #fff);
}
.output-folder-search:focus-within {
  border-color: color-mix(in srgb, var(--color-ink) 32%, transparent);
  background: #fff;
  box-shadow: 0 0 0 3px rgb(11 11 12 / 0.045);
}
.output-folder--compact .output-folder-search {
  height: 30px;
  border-radius: 9px;
  padding: 0 0.375rem 0 0.5rem;
}

/* card 风格：聊天交付、流程概览、运行详情等卡片内 */
.output-folder--card {
  overflow: hidden;
  border: 1px solid var(--color-line);
  border-radius: 16px;
  background: #fff;
}
.output-folder--card .output-folder-head {
  padding: 0.75rem 0.875rem;
  transition: background-color 150ms ease;
}
.output-folder--card:not(.is-open) .output-folder-head:hover {
  background: color-mix(in srgb, var(--color-paper) 60%, #fff);
}
.output-folder--card.is-open .output-folder-head {
  border-bottom: 1px solid #f0f0f4;
  background: color-mix(in srgb, var(--color-paper) 55%, #fff);
}
.output-folder--card .output-folder-body {
  padding: 0.5rem 0.75rem 0.625rem;
}
.output-folder--card .output-folder-toolbar {
  margin-bottom: 0.5rem;
}

/* compact 风格：右侧工作区面板、流程图右侧检查器等窄面板 */
.output-folder--compact {
  overflow: hidden;
  border: 1px solid color-mix(in srgb, var(--color-line) 85%, transparent);
  border-radius: 12px;
  background: #fff;
}
.output-folder--compact .output-folder-head {
  padding: 0.5rem 0.625rem;
  transition: background-color 150ms ease;
}
.output-folder--compact:not(.is-open) .output-folder-head:hover {
  background: color-mix(in srgb, var(--color-paper) 55%, #fff);
}
.output-folder--compact.is-open .output-folder-head {
  border-bottom: 1px solid #f0f0f4;
  background: color-mix(in srgb, var(--color-paper) 50%, #fff);
}
.output-folder--compact .output-folder-body {
  padding: 0.375rem 0.5rem 0.5rem;
}
.output-folder--compact .output-folder-toolbar {
  margin-bottom: 0.4375rem;
}
</style>
