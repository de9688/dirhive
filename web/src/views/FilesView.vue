<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, ApiError, downloadUrl, zipUrl } from '../api'
import { favoriteOf, loadFavorites, recordOpened, toggleFavorite } from '../bookmarks'
import BatchRenameDialog from '../components/BatchRenameDialog.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import ContextMenu, { type MenuItem } from '../components/ContextMenu.vue'
import FolderPicker, { type Conflict } from '../components/FolderPicker.vue'
import ArchiveModal from '../components/ArchiveModal.vue'
import ArchiveCleanDialog, { type CleanOptions } from '../components/ArchiveCleanDialog.vue'
import ExtractDialog, { type ExtractOptions } from '../components/ExtractDialog.vue'
import FileIcon from '../components/FileIcon.vue'
import Icon from '../components/Icon.vue'
import PreviewModal from '../components/PreviewModal.vue'
import PromptDialog from '../components/PromptDialog.vue'
import ShareDialog from '../components/ShareDialog.vue'
import TextEditor from '../components/TextEditor.vue'
import TextToolsDialog, { type TextTool } from '../components/TextToolsDialog.vue'
import ToolsMenu, { type ToolItem } from '../components/ToolsMenu.vue'
import { ARCHIVE_TOOLS, isToolKey, TEXT_TOOLS, TOOL_NEEDS, toolLabelKey } from '../tools'
import PackDialog, { type PackOptions } from '../components/PackDialog.vue'
import AddToArchiveDialog, { type AddOptions } from '../components/AddToArchiveDialog.vue'
import ConvertArchiveDialog from '../components/ConvertArchiveDialog.vue'
import { formatCount, formatDate, formatSize, joinPath } from '../format'
import { errorText, hasKey, t, type Key } from '../i18n'
import { cancelJob, FINISHED, followJob, jobProgress, onTransferEnd, structureProgress, trackTransfer, transfers } from '../jobs'
import { can, locationById, refreshLocations, session } from '../session'
import { notify, notifyError } from '../toast'
import type { Entry, Job, Listing, OpResult } from '../types'
import { addUploads, onUploaded, type PickedFile } from '../uploads'

type SortKey = 'name' | 'size' | 'mtime'
const PAGE = 200 // the first page, so the folder shows at once
const MORE = 1000 // the rest of the folder loads by itself, in bigger pages
const SHOW_STEP = 500 // rows put on the page at a time, as the user scrolls

const route = useRoute()
const router = useRouter()

const locationId = computed(() => Number(route.params.id))
const path = computed(() => {
  const raw = route.params.path
  return Array.isArray(raw) ? raw.filter(Boolean).join('/') : (raw ?? '')
})
const segments = computed(() => (path.value ? path.value.split('/') : []))
const location = computed(() => locationById(locationId.value))
const canWrite = computed(() => can(location.value, 'write'))
const canManage = computed(() => can(location.value, 'manage'))
// Copying needs somewhere to write to, here or in another location.
const canCopy = computed(() => session.locations.some((l) => l.enabled && can(l, 'write')))
// Refreshing the root is a full index, which needs manage access.
const canRefresh = computed(() => (path.value ? canWrite.value : canManage.value))

const items = ref<Entry[]>([])
const parent = ref<Entry | null>(null)
const cursor = ref<string | null>(null)
const loading = ref(false)
const loadError = ref<ApiError | null>(null)
const saved = JSON.parse(localStorage.getItem('dirhive.sort') ?? '{}') as { sort?: SortKey; order?: 'asc' | 'desc' }
const sort = ref<SortKey>(saved.sort ?? 'name')
const order = ref<'asc' | 'desc'>(saved.order ?? 'asc')
const selected = ref(new Set<string>())
const view = ref<'list' | 'grid'>(localStorage.getItem('dirhive.view') === 'grid' ? 'grid' : 'list')
const files = computed(() => items.value.filter((e) => e.kind === 'file'))
const previewing = ref<number | null>(null)
const archiveOpen = ref<Entry | null>(null)
const extracting = ref<Entry | null>(null)
const extractPicked = ref<string[]>([])
const cleaning = ref<Entry | null>(null)
const merging = ref<Entry[] | null>(null)
const mergingLeftOut = ref(0)
const pickingByType = ref(false)
const pickTypesInitial = localStorage.getItem('dirhive.pickTypes') ?? 'txt'
const packing = ref<Entry[] | null>(null)
const adding = ref<Entry[] | null>(null)
const converting = ref<Entry | null>(null)
/** Ticked entries of an archive to remove, or one to rename (from the archive browser). */
const archiveRemove = ref<{ entry: Entry; entries: string[] } | null>(null)
const archiveRename = ref<{ entry: Entry; path: string; isDir: boolean } | null>(null)
const sharing = ref<Entry | null>(null)
const editing = ref<string | null>(null) // the path of the file open in the editor
let lastClicked = -1
let generation = 0

const job = ref<Job | null>(null)
let stopFollowing: (() => void) | null = null

type Dialog = 'newFolder' | 'newFile' | 'rename' | 'batchRename' | 'move' | 'copy' | 'trash' | null
const dialog = ref<Dialog>(null)
// The entry being renamed is fixed when the dialog opens: the selection changes under it.
const renaming = ref<Entry | null>(null)
const dragging = ref(false)
// The right-click menu: where it opened, and on which entry.
const menu = ref<{ x: number; y: number; entry: Entry } | null>(null)
const scroller = ref<HTMLElement | null>(null)
const sentinel = ref<HTMLElement | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const folderInput = ref<HTMLInputElement | null>(null)
const observer = shallowRef<IntersectionObserver | null>(null)

// The whole folder is loaded before anything can be ticked: a selection of part of it
// would act on less than the user sees as "all".
const restFailed = ref(false)
const complete = computed(() => !cursor.value && !loading.value && !loadError.value)
// Every entry is in memory; only the first rows are drawn, more as the user scrolls.
const shown = ref(SHOW_STEP)
const visible = computed(() => items.value.slice(0, shown.value))
let rest: Promise<void> = Promise.resolve()

const selectedEntries = computed(() => items.value.filter((e) => selected.value.has(e.path)))
const single = computed(() => (selectedEntries.value.length === 1 ? selectedEntries.value[0] : null))
const allSelected = computed(() => items.value.length > 0 && selected.value.size === items.value.length)

/** Load the folder: its first page, then (by itself) the rest. Resolves once all of it is in. */
async function load() {
  const gen = ++generation
  cursor.value = null
  loadError.value = null
  restFailed.value = false
  loading.value = true
  try {
    const page = await api.get<Listing>(`/locations/${locationId.value}/entries`, {
      path: path.value, sort: sort.value, order: order.value, limit: PAGE,
    })
    if (gen !== generation) return
    parent.value = page.parent
    items.value = page.items
    cursor.value = page.next_cursor
  } catch (e) {
    if (gen !== generation) return
    items.value = []
    parent.value = null
    if (e instanceof ApiError) loadError.value = e
    else notifyError(e)
    return
  } finally {
    if (gen === generation) loading.value = false
  }
  rest = loadRest(gen)
  void reveal(gen)
  await rest
  if (gen === generation && complete.value && selected.value.size) {
    // Entries that are gone (put in the trash by a job, say) are not selected any more.
    const there = new Set(items.value.map((e) => e.path))
    const still = [...selected.value].filter((p) => there.has(p))
    if (still.length !== selected.value.size) selected.value = new Set(still)
  }
}

/** Fetch the pages after the first one, one after another, until the folder is complete. */
async function loadRest(gen: number) {
  restFailed.value = false
  while (cursor.value && gen === generation) {
    loading.value = true
    try {
      const page = await api.get<Listing>(`/locations/${locationId.value}/entries`, {
        path: path.value, sort: sort.value, order: order.value, limit: MORE, cursor: cursor.value,
      })
      if (gen !== generation) return
      items.value = items.value.concat(page.items)
      cursor.value = page.next_cursor
    } catch (e) {
      if (gen !== generation) return
      restFailed.value = true // the button below tries again
      notifyError(e)
      return
    } finally {
      if (gen === generation) loading.value = false
    }
    void fill()
  }
}

function retryRest() {
  rest = loadRest(generation)
}

/** Coming from search or the space page: select the named entry and scroll to it. */
async function reveal(gen: number) {
  const name = typeof route.query.select === 'string' ? route.query.select : ''
  if (!name) return
  await rest // the entry may be on any page; it is ticked once the whole folder is in
  if (gen !== generation || route.query.select !== name) return
  const index = items.value.findIndex((e) => e.name === name)
  if (index < 0) return
  const found = items.value[index]
  if (index >= shown.value) shown.value = index + SHOW_STEP
  selected.value = new Set([found.path])
  await nextTick()
  scroller.value?.querySelector(`[data-name="${CSS.escape(name)}"]`)?.scrollIntoView({ block: 'center' })
  if (route.query.open === '1') {
    // From the favourites or recent files: show the file, once.
    router.replace({ query: { ...route.query, open: undefined } })
    if (found.kind === 'file') show(found)
  }
}

function reset() {
  selected.value = new Set()
  menu.value = null
  previewing.value = null
  lastClicked = -1
  shown.value = SHOW_STEP
  scroller.value?.scrollTo({ top: 0 })
  void load()
}

watch([locationId, path], reset)
// Already in the folder, and asked to show something in it (from favourites or recent files).
watch(() => route.query.select, (name) => {
  if (name) void reveal(generation)
})
watch([sort, order], () => {
  localStorage.setItem('dirhive.sort', JSON.stringify({ sort: sort.value, order: order.value }))
  reset()
})

function setSort(key: SortKey) {
  if (sort.value === key) order.value = order.value === 'asc' ? 'desc' : 'asc'
  else {
    sort.value = key
    order.value = key === 'name' ? 'asc' : 'desc'
  }
}

// -- following index jobs ------------------------------------------------------

function follow(id: number) {
  stopFollowing?.()
  stopFollowing = followJob(id, (update) => {
    job.value = update
    if (FINISHED.has(update.state)) {
      stopFollowing = null
      if (update.state === 'failed') notify(`${t('jobs.state.failed')}: ${update.error}`, 'error', 8000)
      window.setTimeout(() => {
        if (job.value?.id === update.id) job.value = null
      }, 1500)
      void refreshLocations()
      void load()
    }
  })
}

watch(
  () => location.value?.index_job_id,
  (id) => {
    if (id && job.value?.id !== id) follow(id)
  },
  { immediate: true },
)

async function refreshFolder() {
  try {
    const result = await api.post<{ job: Job; existing?: boolean }>(
      `/locations/${locationId.value}/index`,
      path.value ? { path: path.value } : undefined,
    )
    job.value = result.job
    follow(result.job.id)
    if (!result.existing) notify(t(path.value ? 'files.refreshStarted' : 'locations.indexStarted'))
  } catch (e) {
    notifyError(e)
  }
}

// -- selection -------------------------------------------------------------------

function toggle(entry: Entry, index: number, event: MouseEvent) {
  if (!complete.value) {
    event.preventDefault()
    return
  }
  const next = new Set(selected.value)
  if (event.shiftKey && lastClicked >= 0) {
    const [a, b] = [Math.min(lastClicked, index), Math.max(lastClicked, index)]
    for (const e of items.value.slice(a, b + 1)) next.add(e.path)
  } else if (next.has(entry.path)) next.delete(entry.path)
  else next.add(entry.path)
  lastClicked = index
  selected.value = next
}

function toggleAll() {
  if (!complete.value) return
  selected.value = allSelected.value ? new Set() : new Set(items.value.map((e) => e.path))
}

/** Select what matches in the folder, once all of it has loaded. */
async function selectEverything(match: (e: Entry) => boolean) {
  const gen = generation
  await rest
  if (gen !== generation || !complete.value) return
  selected.value = new Set(items.value.filter(match).map((e) => e.path))
  if (!selected.value.size) notify(t('files.noneMatch'), 'info')
}

async function selectByType(value: string) {
  const exts = value.split(/[\s,;]+/).map((x) => x.trim().replace(/^\*?\./, '').toLowerCase()).filter(Boolean)
  if (!exts.length) throw new Error(t('files.giveExtension'))
  localStorage.setItem('dirhive.pickTypes', exts.join(' '))
  await selectEverything((e) => e.kind === 'file' && exts.some((x) => e.name.toLowerCase().endsWith(`.${x}`)))
}

function onKey(event: KeyboardEvent) {
  const target = event.target as HTMLElement
  // Typing in a text field is not a command; a ticked checkbox keeps focus, and that is fine.
  if (menu.value || dialog.value || editing.value || previewing.value !== null || archiveOpen.value || extracting.value || cleaning.value || merging.value || packing.value || adding.value || converting.value || pickingByType.value || archiveRemove.value || archiveRename.value || target.closest('input:not([type=checkbox]), textarea, select, [contenteditable]')) return
  if (event.key === 'Escape') selected.value = new Set()
  else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'a' && items.value.length && !complete.value) event.preventDefault()
  else if (!complete.value) return
  else if ((event.key === 'Delete' || event.key === 'Backspace') && selected.value.size && canWrite.value) dialog.value = 'trash'
  else if (event.key === 'F2' && single.value && canWrite.value) openRename()
  else if (event.key === 'F2' && selected.value.size > 1 && canWrite.value) dialog.value = 'batchRename'
  else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'a' && items.value.length) {
    event.preventDefault()
    selected.value = new Set(items.value.map((e) => e.path))
  }
}

// -- the right-click menu -------------------------------------------------------------

/** A right click (or the menu key) on a row or tile: the selection bar's actions at the pointer.
 * An entry that is not ticked becomes the selection on its own, as in a desktop file manager;
 * a ticked one keeps the selection. With Shift the browser's own menu shows instead. */
function openMenu(event: MouseEvent, entry: Entry, index: number) {
  if (event.shiftKey) return
  event.preventDefault()
  if (complete.value && !selected.value.has(entry.path)) {
    selected.value = new Set([entry.path])
    lastClicked = index
  }
  let { clientX: x, clientY: y } = event
  if (!x && !y) {
    // From the keyboard: under the row, where its name starts.
    const box = (event.currentTarget as HTMLElement).getBoundingClientRect()
    x = box.left + 40
    y = box.bottom
  }
  menu.value = { x, y, entry }
}

const menuItems = computed<MenuItem[]>(() => {
  const entry = menu.value?.entry
  if (!entry) return []
  const openable = entry.kind === 'dir' || entry.kind === 'file'
  const open: MenuItem = { key: 'open', label: t('files.open'), icon: entry.kind === 'dir' ? 'folder' : 'file' }
  // Nothing can be ticked until the whole folder is in (see "complete"): only open it.
  if (!complete.value) return [...(openable ? [open] : []), { key: 'loading', label: t('files.stillLoading'), disabled: true }]
  const one = single.value
  const out: MenuItem[] = []
  if (one && openable) out.push(open)
  if (one && one.preview === 'text' && canWrite.value) out.push({ key: 'edit', label: t('editor.edit'), icon: 'edit' })
  out.push(one && one.kind === 'file'
    ? { key: 'download', label: t('files.download'), icon: 'download' }
    : { key: 'zip', label: t('files.downloadZip'), icon: 'download' })
  if (one && openable && location.value?.sharing) out.push({ key: 'share', label: t('share.button'), icon: 'share' })
  if (one && openable) {
    out.push({ key: 'star', label: t(starredHere.value.has(one.path) ? 'favorites.unstar' : 'favorites.star'), icon: 'star' })
  }
  const changes: MenuItem[] = []
  if (canCopy.value) changes.push({ key: 'copy', label: t('files.copyTo'), icon: 'copy' })
  if (canWrite.value) {
    changes.push(one
      ? { key: 'rename', label: t('files.rename'), icon: 'rename' }
      : { key: 'batchRename', label: t('files.batchRename'), icon: 'rename' })
    changes.push({ key: 'move', label: t('files.moveTo'), icon: 'move' })
  }
  if (changes.length) out.push({ key: 'sep-changes', label: '', divider: true }, ...changes)
  if (canWrite.value) out.push({ key: 'sep-trash', label: '', divider: true }, { key: 'trash', label: t('files.trash'), icon: 'trash', danger: true })
  return out
})

const menuHeading = computed(() => (complete.value && selected.value.size > 1 ? t('files.selected', { n: selected.value.size }) : ''))

function pickMenu(key: string) {
  const entry = menu.value?.entry
  menu.value = null
  if (!entry) return
  const one = single.value
  if (key === 'open') {
    if (entry.kind === 'dir') void router.push(folderRoute(entry))
    else show(entry)
  } else if (key === 'edit' && one) edit(one)
  else if (key === 'download' && one) download(one)
  else if (key === 'zip') downloadZip()
  else if (key === 'share' && one) sharing.value = one
  else if (key === 'star' && one) void star(one.path)
  else if (key === 'rename' && one) openRename()
  else if (key === 'copy' || key === 'batchRename' || key === 'move' || key === 'trash') dialog.value = key
}

// -- operations ---------------------------------------------------------------------

function report(results: OpResult[], doneKey: 'files.moved' | 'files.trashed') {
  const failed = results.filter((r) => !r.ok)
  const done = results.length - failed.length
  if (done) notify(t(doneKey, { n: done }), 'success')
  if (failed.length) {
    const first = failed[0]
    const why = errorText(new ApiError(0, first.error?.code ?? 'error', first.error?.message ?? ''))
    notify(t('files.someFailed', { n: failed.length, first: `${first.path}: ${why}` }), 'error', 9000)
  }
  selected.value = new Set(failed.map((r) => r.path))
}

async function afterChange() {
  await load()
  void refreshLocations()
  void loadFavorites() // their paths follow renames and moves
}

async function createFolder(name: string) {
  await api.post(`/locations/${locationId.value}/folders`, { path: joinPath(path.value, name) })
  notify(t('files.created'), 'success')
  await afterChange()
}

function openRename() {
  renaming.value = single.value
  dialog.value = 'rename'
}

async function rename(name: string) {
  if (!renaming.value) return
  await api.post(`/locations/${locationId.value}/rename`, { path: renaming.value.path, name })
  notify(t('files.renamed'), 'success')
  selected.value = new Set([joinPath(path.value, name)])
  await afterChange()
}

function renamedMany(results: OpResult[]) {
  const failed = results.filter((r) => !r.ok)
  const done = results.filter((r) => r.ok && !r.unchanged).length
  if (done) notify(t('files.renamedMany', { n: done }), 'success')
  if (failed.length) {
    const first = failed[0]
    const why = errorText(new ApiError(0, first.error?.code ?? 'error', first.error?.message ?? ''))
    notify(t('files.someFailed', { n: failed.length, first: `${first.path.split('/').pop()}: ${why}` }), 'error', 9000)
  }
  selected.value = new Set(results.map((r) => (r.ok && r.to ? r.to : r.path)))
  void afterChange()
}

async function createFile(name: string) {
  const filePath = joinPath(path.value, name)
  await api.put(`/locations/${locationId.value}/edit`, { path: filePath, text: '', version: null })
  await afterChange()
  selected.value = new Set([filePath])
  editing.value = filePath
}

function edit(entry: Entry) {
  previewing.value = null
  editing.value = entry.path
}

function closeEditor(saved: Entry | null) {
  editing.value = null
  if (saved) void afterChange()
}

const folderStarred = computed(() => !!path.value && !!favoriteOf(locationId.value, path.value))
const starredHere = computed(() => {
  const set = new Set<string>()
  for (const e of items.value) if (favoriteOf(locationId.value, e.path)) set.add(e.path)
  return set
})

async function star(itemPath: string) {
  try {
    const now = await toggleFavorite(locationId.value, itemPath)
    notify(t(now ? 'favorites.added' : 'favorites.removed'), 'success', 2000)
  } catch (e) {
    notifyError(e)
  }
}

/** Moving and trashing are done while the request waits, at most BATCH items a request:
 * a bigger selection is sent in parts, one after the other. */
const BATCH = 1000
/** Copying is a background job, of at most this many items: a bigger selection is sent
 * as several jobs, one after the other. */
const COPY_MAX = 10_000

function inBatches<T>(items: T[]): T[][] {
  const out: T[][] = []
  for (let i = 0; i < items.length; i += BATCH) out.push(items.slice(i, i + BATCH))
  return out
}

async function move(target: string, targetLocationId: number) {
  const paths = [...selected.value]
  const results: OpResult[] = []
  let queued = 0
  try {
    for (const part of inBatches(paths)) {
      const result = await api.post<{ results: OpResult[]; job: Job | null }>(`/locations/${locationId.value}/move`, {
        paths: part, target, target_location_id: targetLocationId,
      })
      if (result.job) {
        trackTransfer(result.job)
        queued += result.job.params.paths?.length ?? part.length
      }
      results.push(...result.results)
    }
  } finally {
    if (queued) notify(t('files.moveStarted', { n: queued }))
    const now = results.filter((r) => !r.queued)
    if (now.length) report(now, 'files.moved')
    else if (results.length) selected.value = new Set()
    if (results.length) await afterChange()
  }
}

async function copy(target: string, targetLocationId: number, onConflict: Conflict) {
  const paths = [...selected.value]
  const parts: string[][] = []
  for (let i = 0; i < paths.length; i += COPY_MAX) parts.push(paths.slice(i, i + COPY_MAX))
  let sent = 0
  try {
    for (const part of parts) {
      const result = await api.post<{ job: Job }>(`/locations/${locationId.value}/copy`, {
        paths: part, target, target_location_id: targetLocationId, on_conflict: onConflict,
      })
      trackTransfer(result.job)
      sent += part.length
    }
  } finally {
    if (sent === paths.length) {
      notify(parts.length > 1
        ? t('files.copyStartedParts', { n: sent.toLocaleString(), parts: parts.length })
        : t('files.copyStarted', { n: sent }))
      selected.value = new Set()
    } else if (sent) {
      // A later part was refused (the picker shows why): what was not sent stays ticked.
      notify(t('files.copyPartly', { n: sent.toLocaleString(), rest: (paths.length - sent).toLocaleString() }), 'error', 10000)
      selected.value = new Set(paths.slice(sent))
    }
  }
}

function stateText(state: string): string {
  const key = `jobs.state.${state}`
  return hasKey(key) ? t(key) : state
}

function transferLabel(job: Job): string {
  const done = job.progress.done ?? 0
  const total = job.progress.total ?? 0
  const amount = total ? `${formatSize(done)} / ${formatSize(total)}` : formatSize(done)
  const name = String(job.params.path ?? '').split('/').pop()
  if (job.kind === 'extract') return `${t('archive.extracting')} ${name} · ${amount}`
  if (job.kind === 'archive_clean') return `${t('clean.running')} ${name}`
  if (job.kind === 'archive_create') return `${t('pack.running')} ${String(job.params.name ?? '')} · ${amount}`
  if (job.kind === 'archive_edit') return `${t('archiveEdit.running')} ${name}`
  if (job.kind === 'archive_convert') return `${t('convert.running')} ${name}`
  if (job.kind === 'text_merge') return `${t('merge.running')} ${job.params.each ? t('merge.runningEach') : String(job.params.name ?? '')} · ${amount}`
  if (job.kind === 'text_compare') return `${t('compare.running')} ${String(job.params.name ?? '')} · ${amount}`
  if (job.kind === 'text_join') return `${t('join.running')} ${String(job.params.name ?? '')} · ${amount}`
  if (job.kind === 'text_append') return `${t('append.running')} ${String(job.params.target ?? '')} · ${amount}`
  if (job.kind === 'text_split') return `${t('split.running')} ${name} · ${amount}`
  return `${t(job.params.op === 'move' ? 'files.moving' : 'files.copying')} · ${amount}`
}

async function stopTransfer(job: Job) {
  try {
    await cancelJob(job.id)
  } catch (e) {
    notifyError(e)
  }
}

const stopTransfersWatch = onTransferEnd((ended) => {
  const ids = [ended.params.source_location_id, ended.params.target_location_id, ended.params.location_id]
  if (ids.includes(locationId.value)) void afterChange()
})

const ZIP_URL_LIMIT = 7000

function downloadZip() {
  const url = zipUrl(locationId.value, path.value, selectedEntries.value.map((e) => e.name))
  if (url.length > ZIP_URL_LIMIT) {
    notify(t('files.zipTooMany'), 'error', 8000)
    return
  }
  window.location.assign(url)
}

async function trash() {
  const results: OpResult[] = []
  try {
    for (const part of inBatches([...selected.value])) {
      const result = await api.post<{ results: OpResult[] }>(`/locations/${locationId.value}/trash`, { paths: part })
      results.push(...result.results)
    }
  } finally {
    // What was trashed before a part failed is reported (and gone from the list) all the same.
    if (results.length) {
      report(results, 'files.trashed')
      await afterChange()
    }
  }
}

function download(entry: Entry) {
  recordOpened(locationId.value, entry.path)
  window.location.assign(downloadUrl(locationId.value, entry.path))
}

function setView(next: 'list' | 'grid') {
  view.value = next
  localStorage.setItem('dirhive.view', next)
}

/** A plain click shows the file; with a modifier key (or the middle button) it downloads. */
function openFile(event: MouseEvent, entry: Entry) {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return
  event.preventDefault()
  show(entry)
}

function show(entry: Entry) {
  if (entry.archive) archiveOpen.value = entry
  else previewing.value = files.value.findIndex((e) => e.path === entry.path)
}

async function startExtract(entry: Entry, options: ExtractOptions) {
  const job = await api.post<Job>(`/locations/${locationId.value}/extract`, {
    path: entry.path, into_folder: options.intoFolder, flatten: options.flatten, skip_junk: options.skipJunk,
    on_conflict: options.onConflict, trash_source: options.trashSource,
    ...(options.password ? { password: options.password } : {}), ...(options.nested ? { nested: options.nested } : {}),
    ...(options.entries.length ? { entries: options.entries } : {}), ...(options.rules ?? {}),
  })
  trackTransfer(job)
  archiveOpen.value = null
  selected.value = new Set()
  notify(t('archive.extractStarted'), 'info')
}

async function startClean(entry: Entry, options: CleanOptions) {
  const job = await api.post<Job>(`/locations/${locationId.value}/archive/clean`, {
    path: entry.path, ...options.rules, replace: options.replace, convert_to: options.convertTo,
  })
  trackTransfer(job)
  selected.value = new Set()
  notify(t('clean.started'), 'info')
}

/** Text files and folders go to the text tools; other chosen files are left out (and said so). */
// The most paths a text tool takes at once (the server's limit). Past it, a whole folder
// ticked with "select all" goes as the folder itself, for the tools that take a folder.
const TEXT_MAX = 10_000
const FOLDER_TOOLS: TextTool[] = ['merge', 'structure', 'stats']
const textChoice = computed(() => selectedEntries.value.filter((e) => e.kind === 'dir' || (e.kind === 'file' && e.preview === 'text')))
const mergeable = computed(() => textChoice.value.length > 0)

async function startEdit(entry: Entry, body: Record<string, unknown>) {
  const job = await api.post<Job>(`/locations/${locationId.value}/archive/edit`, { path: entry.path, ...body })
  trackTransfer(job)
  selected.value = new Set()
  notify(t('archiveEdit.started'), 'info')
}

async function startConvert(body: Record<string, unknown>) {
  const job = await api.post<Job>(`/locations/${locationId.value}/archive/convert`, body)
  trackTransfer(job)
  selected.value = new Set()
  notify(t('convert.started'), 'info')
}

async function removeTicked(entry: Entry, entries: string[]) {
  const job = await api.post<Job>(`/locations/${locationId.value}/archive/clean`, { path: entry.path, entries })
  trackTransfer(job)
  notify(t('clean.started'), 'info')
}

function renameInside(target: { entry: Entry; path: string }, name: string): Promise<void> {
  const cut = target.path.lastIndexOf('/')
  return startEdit(target.entry, { rename: [[target.path, cut >= 0 ? `${target.path.slice(0, cut)}/${name}` : name]] })
}

/** Archives in this folder the selection could be added to. */
const archivesHere = computed(() => items.value.filter((e) => e.kind === 'file' && e.archive))

// -- the tools menus -------------------------------------------------------------------------

const textStart = ref<TextTool>('merge')
const plainChoice = computed(() => selectedEntries.value.every((e) => e.kind === 'file' || e.kind === 'dir'))

/** Why a text tool cannot be used with what is chosen ('' when it can). With nothing
 *  chosen, the tools that take a folder work on the folder shown. */
function textBlocked(tab: TextTool): string {
  if (!canWrite.value) return t('tools.needWrite')
  const n = selected.value.size ? textChoice.value.length : 1
  if (selected.value.size && !n) return t('tools.needText')
  if (selected.value.size && n > TEXT_MAX) {
    if (!FOLDER_TOOLS.includes(tab)) return t('tools.textTooManyPair', { n: TEXT_MAX.toLocaleString() })
    if (!allSelected.value) return t('tools.textTooMany', { n: TEXT_MAX.toLocaleString() })
  }
  if (tab === 'split' && !(single.value?.kind === 'file' && single.value.preview === 'text')) return t('tools.needOneText')
  if ((tab === 'compare' || tab === 'join' || tab === 'append') && (!selected.value.size || n < 2)) return t('tools.needTwo')
  if (tab === 'append' && !textChoice.value.some((e) => e.kind === 'file')) return t('tools.needTwo')
  return ''
}

function archiveBlocked(key: string): string {
  if (!canWrite.value) return t('tools.needWrite')
  // Packing and adding to an archive send the ticked paths one by one: the server's limit.
  const tooMany = selected.value.size > COPY_MAX ? COPY_MAX.toLocaleString() : ''
  if (key === 'pack') {
    if (!selected.value.size || !plainChoice.value) return t('tools.needFiles')
    return tooMany ? t('tools.packTooMany', { n: tooMany }) : ''
  }
  if (key === 'addTo') {
    if (!selected.value.size || !plainChoice.value) return t('tools.needFiles')
    if (tooMany) return t('tools.addToTooMany', { n: tooMany })
    return archivesHere.value.some((a) => !selected.value.has(a.path)) ? '' : t('tools.needArchiveHere')
  }
  return single.value?.archive ? '' : t('tools.needArchive')
}

const archiveItems = computed<ToolItem[]>(() => ARCHIVE_TOOLS.map((key) => ({
  key: `archive:${key}`, group: t('tools.archives'), label: t(`tools.archive.${key}`), desc: t(`tools.archive.${key}Desc`),
  disabled: archiveBlocked(key) || undefined,
})))
const textItems = computed<ToolItem[]>(() => TEXT_TOOLS.map((tab) => ({
  key: `text:${tab}`, group: t('tools.text'), label: t(`textTools.tab.${tab}`), desc: t(`textTools.about.${tab}`),
  disabled: textBlocked(tab) || undefined,
})))
const allTools = computed(() => [...textItems.value, ...archiveItems.value])

function runTool(key: string) {
  if (!complete.value) return
  const [kind, name] = key.split(':')
  if (kind === 'text') {
    textStart.value = name as TextTool
    if (selected.value.size && textChoice.value.length > TEXT_MAX) {
      // Every item of the folder ticked, too many to send one by one: the folder itself.
      const name = segments.value.at(-1) ?? location.value?.name ?? ''
      notify(t('files.textWholeFolder', { n: textChoice.value.length.toLocaleString(), max: TEXT_MAX.toLocaleString(), name }), 'info', 8000)
      mergingLeftOut.value = 0
      merging.value = [{ path: path.value, name, kind: 'dir', size: 0 } as Entry]
    } else if (selected.value.size) {
      mergingLeftOut.value = selectedEntries.value.length - textChoice.value.length
      merging.value = textChoice.value
    } else {
      // Nothing chosen: the folder shown.
      mergingLeftOut.value = 0
      const here = { path: path.value, name: segments.value.at(-1) ?? location.value?.name ?? '', kind: 'dir', size: 0 }
      merging.value = [here as Entry]
    }
    return
  }
  const entry = single.value
  if (name === 'extract' && entry) { extractPicked.value = []; extracting.value = entry }
  else if (name === 'open' && entry) archiveOpen.value = entry
  else if (name === 'clean' && entry) cleaning.value = entry
  else if (name === 'convert' && entry) converting.value = entry
  else if (name === 'pack') packing.value = selectedEntries.value
  else if (name === 'addTo') adding.value = selectedEntries.value
}

// -- a tool picked on the toolbox page (?tool=<key>) ------------------------------------------

const pickedTool = computed(() => (isToolKey(route.query.tool) ? route.query.tool : ''))
/** Why the picked tool cannot run on what is ticked ('' when it can). */
const pickedBlocked = computed(() => {
  const key = pickedTool.value
  if (!key) return ''
  const [kind, name] = key.split(':')
  return kind === 'text' ? textBlocked(name as TextTool) : archiveBlocked(name)
})
const pickedText = computed(() => {
  const key = pickedTool.value
  if (!key) return ''
  const tool = t(toolLabelKey(key) as Key)
  return pickedBlocked.value
    ? t('toolbox.banner', { tool, need: t(`toolbox.need.${TOOL_NEEDS[key]}` as Key) })
    : t('toolbox.bannerReady', { tool })
})

function dropPickedTool() {
  router.replace({ query: { ...route.query, tool: undefined } })
}

function startPickedTool() {
  if (!pickedTool.value || pickedBlocked.value || !complete.value) return
  runTool(pickedTool.value)
  dropPickedTool()
}

/** Folder links keep the picked tool, so the user can browse to the right folder. */
function keepTool<T extends object>(to: T): T & { query?: Record<string, string> } {
  return pickedTool.value ? { ...to, query: { tool: pickedTool.value } } : to
}

async function startPack(entries: Entry[], options: PackOptions) {
  const job = await api.post<Job>(`/locations/${locationId.value}/archive/create`, {
    paths: entries.map((e) => e.path), dest: path.value, ...options,
  })
  trackTransfer(job)
  selected.value = new Set()
  notify(t('pack.started'), 'info')
}

async function startText(tool: Exclude<TextTool, 'stats' | 'structure'>, body: Record<string, unknown>) {
  const job = await api.post<Job>(`/locations/${locationId.value}/text/${tool}`, body)
  trackTransfer(job)
  selected.value = new Set()
  notify(t(body.structure ? 'textTools.started.structure' : `textTools.started.${tool}`), 'info')
}

function openTile(event: MouseEvent, entry: Entry, index: number) {
  if ((event.target as HTMLElement).closest('input, a')) return
  if (event.ctrlKey || event.metaKey || event.shiftKey) {
    toggle(entry, index, event)
    return
  }
  if (entry.kind === 'dir') router.push(folderRoute(entry))
  else if (entry.kind === 'file') show(entry)
}

// -- uploads ------------------------------------------------------------------------

function pickFiles() {
  fileInput.value?.click()
}

function pickFolder() {
  folderInput.value?.click()
}

function onPicked(event: Event) {
  const input = event.target as HTMLInputElement
  // From a folder picker, each file knows its path inside the chosen folder.
  const files = [...(input.files ?? [])].map((file) => ({ file, relPath: file.webkitRelativePath || file.name }))
  if (files.length) addUploads(locationId.value, path.value, files)
  input.value = ''
}

function readEntries(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve, reject) => reader.readEntries(resolve, reject))
}

/** Everything inside dropped folders: the files, and folders that have nothing in them. */
async function collect(entries: FileSystemEntry[]): Promise<{ files: PickedFile[]; emptyDirs: string[] }> {
  const files: PickedFile[] = []
  const emptyDirs: string[] = []
  const walk = async (entry: FileSystemEntry, prefix: string): Promise<void> => {
    const rel = prefix + entry.name
    if (entry.isFile) {
      const file = await new Promise<File>((resolve, reject) => (entry as FileSystemFileEntry).file(resolve, reject))
      files.push({ file, relPath: rel })
    } else if (entry.isDirectory) {
      const reader = (entry as FileSystemDirectoryEntry).createReader()
      const children: FileSystemEntry[] = []
      for (;;) {
        const batch = await readEntries(reader) // a few at a time, until an empty batch
        if (!batch.length) break
        children.push(...batch)
      }
      if (!children.length) emptyDirs.push(rel)
      for (const child of children) await walk(child, `${rel}/`)
    }
  }
  for (const entry of entries) await walk(entry, '')
  return { files, emptyDirs }
}

function onDragOver(event: DragEvent) {
  if (!canWrite.value || !event.dataTransfer?.types.includes('Files')) return
  event.preventDefault()
  event.dataTransfer.dropEffect = 'copy'
  dragging.value = true
}

function onDragLeave(event: DragEvent) {
  if (!scroller.value?.contains(event.relatedTarget as Node | null)) dragging.value = false
}

async function onDrop(event: DragEvent) {
  dragging.value = false
  if (!canWrite.value || !event.dataTransfer) return
  event.preventDefault()
  // The dropped items can only be read during the event: take them now, walk folders after.
  const entries: FileSystemEntry[] = []
  const plain: PickedFile[] = []
  const list = event.dataTransfer.items
  for (let i = 0; i < list.length; i++) {
    const item = list[i]
    if (item.kind !== 'file') continue
    const entry = item.webkitGetAsEntry?.()
    if (entry) entries.push(entry)
    else {
      const file = item.getAsFile()
      if (file) plain.push({ file, relPath: file.name })
    }
  }
  const locId = locationId.value
  const dir = path.value
  try {
    const { files, emptyDirs } = await collect(entries)
    for (const rel of emptyDirs) {
      try {
        await api.post(`/locations/${locId}/folders`, { path: joinPath(dir, rel), parents: true })
      } catch (e) {
        if (!(e instanceof ApiError && e.code === 'already_exists')) notifyError(e)
      }
    }
    if (files.length || plain.length) addUploads(locId, dir, [...plain, ...files])
    else if (emptyDirs.length) await afterChange()
  } catch (e) {
    notifyError(e)
  }
}

let reloadTimer = 0
const stopUploads = onUploaded((locId, dir) => {
  if (locId !== locationId.value || dir !== path.value) return
  window.clearTimeout(reloadTimer)
  reloadTimer = window.setTimeout(() => void afterChange(), 700)
})

// -- drawing more rows as the user scrolls ----------------------------------------

/** Draw more of the loaded rows while the end of the list is (nearly) in view. */
async function fill() {
  for (let i = 0; i < 400 && shown.value < items.value.length; i++) {
    const end = sentinel.value?.getBoundingClientRect().top ?? Infinity
    const bottom = scroller.value?.getBoundingClientRect().bottom ?? 0
    if (end > bottom + 400) return
    shown.value += SHOW_STEP
    await nextTick()
  }
}

onMounted(() => {
  document.addEventListener('keydown', onKey)
  if (folderInput.value) folderInput.value.webkitdirectory = true
  observer.value = new IntersectionObserver(
    (entries) => {
      if (entries.some((e) => e.isIntersecting)) void fill()
    },
    { root: scroller.value, rootMargin: '400px' },
  )
  if (sentinel.value) observer.value.observe(sentinel.value)
  void load()
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKey)
  observer.value?.disconnect()
  stopFollowing?.()
  stopUploads()
  stopTransfersWatch()
  window.clearTimeout(reloadTimer)
})

function folderRoute(entry: Entry) {
  return keepTool({ name: 'files', params: { id: locationId.value, path: entry.path.split('/') } })
}

function crumbRoute(i: number) {
  return keepTool({ name: 'files', params: { id: locationId.value, path: segments.value.slice(0, i + 1) } })
}

function goUp() {
  router.push(keepTool({ name: 'files', params: { id: locationId.value, path: segments.value.slice(0, -1) } }))
}
</script>

<template>
  <header class="topbar">
    <nav class="crumbs grow" aria-label="breadcrumb">
      <router-link v-if="segments.length" :to="keepTool({ name: 'files', params: { id: locationId, path: [] } })">{{ location?.name }}</router-link>
      <span v-else class="current">{{ location?.name }}</span>
      <template v-for="(segment, i) in segments" :key="i">
        <Icon name="right" :size="15" />
        <span v-if="i === segments.length - 1" class="current">{{ segment }}</span>
        <router-link v-else :to="crumbRoute(i)">{{ segment }}</router-link>
      </template>
    </nav>
    <div class="toolbar">
      <span v-if="location && !canWrite" class="badge">{{ t('files.readOnly') }}</span>
      <div class="segmented" role="group" :aria-label="t('files.view')">
        <button class="btn icon-btn" :class="{ active: view === 'list' }" :title="t('files.viewList')" :aria-pressed="view === 'list'" @click="setView('list')"><Icon name="list" :size="17" /></button>
        <button class="btn icon-btn" :class="{ active: view === 'grid' }" :title="t('files.viewGrid')" :aria-pressed="view === 'grid'" @click="setView('grid')"><Icon name="grid" :size="17" /></button>
      </div>
      <router-link class="btn icon-btn" :title="t('space.searchHere')" :to="{ name: 'search', params: { id: locationId }, query: path ? { path } : {} }">
        <Icon name="search" :size="17" />
      </router-link>
      <router-link class="btn icon-btn" :title="t('nav.space')" :to="{ name: 'space', params: { id: locationId, path: segments } }">
        <Icon name="pie" :size="17" />
      </router-link>
      <button class="btn" :title="complete ? t('files.selectByType') : t('files.stillLoading')" :disabled="!items.length || !complete" @click="pickingByType = true">
        <Icon name="check" :size="17" />{{ t('files.selectByTypeShort') }}
      </button>
      <ToolsMenu v-if="complete" :label="t('tools.button')" icon="menu" :items="allTools" @pick="runTool" />
      <button v-else class="btn" disabled :title="t('files.stillLoading')"><Icon name="menu" :size="17" />{{ t('tools.button') }}</button>
      <button v-if="canRefresh" class="btn icon-btn" :title="t('files.refresh')" :disabled="!!job" @click="refreshFolder">
        <Icon name="refresh" :size="17" />
      </button>
      <button
        v-if="path"
        class="btn icon-btn"
        :title="t(folderStarred ? 'favorites.unstarFolder' : 'favorites.starFolder')"
        :aria-pressed="folderStarred"
        @click="star(path)"
      ><Icon name="star" :size="17" :class="{ starred: folderStarred }" /></button>
      <template v-if="canWrite">
        <button class="btn" :disabled="!parent" :title="t('files.newFolder')" @click="dialog = 'newFolder'"><Icon name="plus" :size="17" /><span class="hide-narrow">{{ t('files.newFolder') }}</span></button>
        <button class="btn icon-btn" :disabled="!parent" :title="t('files.newFile')" @click="dialog = 'newFile'"><Icon name="file-plus" :size="17" /></button>
        <button class="btn" :disabled="!parent" :title="t('files.uploadFolder')" @click="pickFolder"><Icon name="folder" :size="17" /><span class="hide-narrow">{{ t('files.uploadFolder') }}</span></button>
        <button class="btn btn-primary" :disabled="!parent" @click="pickFiles"><Icon name="upload" :size="17" />{{ t('files.upload') }}</button>
        <input ref="fileInput" type="file" multiple hidden @change="onPicked" />
        <input ref="folderInput" type="file" multiple hidden @change="onPicked" />
      </template>
    </div>
  </header>

  <section
    ref="scroller"
    class="content"
    :class="{ 'drop-target': dragging }"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <div v-if="job && !FINISHED.has(job.state)" class="notice">
      <Icon name="refresh" :size="17" />
      <div class="grow stack" style="gap: 6px">
        <div>
          {{ job.params.path ? t('files.refreshStarted') : t('files.indexing') }}
          <span class="muted">{{ job.progress.message }}</span>
        </div>
        <div class="progress" :class="{ indeterminate: jobProgress(job) === null }">
          <div :style="{ width: `${jobProgress(job) ?? 0}%` }" />
        </div>
      </div>
    </div>

    <div v-for="tr in transfers.items" :key="tr.id" class="notice">
      <Icon :name="tr.kind.startsWith('archive_') || tr.kind === 'extract' ? 'archive' : tr.kind.startsWith('text_') ? 'file' : tr.params.op === 'move' ? 'move' : 'copy'" :size="17" />
      <div class="grow stack" style="gap: 6px; min-width: 0">
        <div class="ellipsis">
          <template v-if="structureProgress(tr)">{{ structureProgress(tr) }}</template>
          <template v-else>
            {{ transferLabel(tr) }}
            <span class="muted">{{ FINISHED.has(tr.state) ? stateText(tr.state) : tr.progress.message }}</span>
          </template>
        </div>
        <div class="progress" :class="{ indeterminate: jobProgress(tr) === null && !FINISHED.has(tr.state) }">
          <div :style="{ width: `${FINISHED.has(tr.state) ? 100 : (jobProgress(tr) ?? 0)}%` }" />
        </div>
      </div>
      <button v-if="!FINISHED.has(tr.state)" class="btn btn-sm btn-ghost" :disabled="tr.cancel_requested" @click="stopTransfer(tr)">
        <Icon name="stop" :size="14" />{{ t('jobs.cancel') }}
      </button>
    </div>

    <div v-if="cursor && !loadError" class="notice">
      <Icon name="refresh" :size="17" />
      <div class="grow">
        {{ t('files.loadingRest', { n: formatCount(items.length) }) }}
      </div>
      <button v-if="restFailed" class="btn btn-sm" @click="retryRest">{{ t('files.retryLoad') }}</button>
    </div>

    <div v-if="selected.size" class="selection-bar">
      <strong>{{ t('files.selected', { n: selected.size }) }}</strong>
      <button class="btn btn-sm btn-ghost" @click="selected = new Set()">{{ t('files.clearSelection') }}</button>
      <span class="grow" />
      <fieldset class="bar-actions" :disabled="!complete">
      <ToolsMenu v-if="canWrite && archiveItems.some((i) => !i.disabled)" small icon="archive" :label="t('tools.archiveMenu')" :items="archiveItems" @pick="runTool" />
      <ToolsMenu v-if="canWrite && mergeable" small icon="file" :label="t('textTools.button')" :items="textItems" @pick="runTool" />
      <button v-if="single && single.preview === 'text' && canWrite" class="btn btn-sm" @click="edit(single)"><Icon name="edit" :size="15" />{{ t('editor.edit') }}</button>
      <button v-if="single && single.kind === 'file'" class="btn btn-sm" @click="download(single)"><Icon name="download" :size="15" />{{ t('files.download') }}</button>
      <button v-else class="btn btn-sm" @click="downloadZip"><Icon name="download" :size="15" />{{ t('files.downloadZip') }}</button>
      <button v-if="single && location?.sharing && (single.kind === 'file' || single.kind === 'dir')" class="btn btn-sm" @click="sharing = single">
        <Icon name="share" :size="15" />{{ t('share.button') }}
      </button>
      <button v-if="single && (single.kind === 'file' || single.kind === 'dir')" class="btn btn-sm" @click="star(single.path)">
        <Icon name="star" :size="15" :class="{ starred: starredHere.has(single.path) }" />{{ t(starredHere.has(single.path) ? 'favorites.unstar' : 'favorites.star') }}
      </button>
      <button v-if="canCopy" class="btn btn-sm" @click="dialog = 'copy'"><Icon name="copy" :size="15" />{{ t('files.copyTo') }}</button>
      <template v-if="canWrite">
        <button v-if="single" class="btn btn-sm" @click="openRename"><Icon name="rename" :size="15" />{{ t('files.rename') }}</button>
        <button v-else class="btn btn-sm" @click="dialog = 'batchRename'"><Icon name="rename" :size="15" />{{ t('files.batchRename') }}</button>
        <button class="btn btn-sm" @click="dialog = 'move'"><Icon name="move" :size="15" />{{ t('files.moveTo') }}</button>
        <button class="btn btn-sm btn-danger" @click="dialog = 'trash'"><Icon name="trash" :size="15" />{{ t('files.trash') }}</button>
      </template>
      </fieldset>
    </div>

    <div v-if="pickedTool" class="tool-banner">
      <Icon name="menu" :size="16" />
      <span>{{ pickedText }}</span>
      <span class="grow" />
      <button class="btn btn-sm btn-primary" :disabled="!!pickedBlocked || !complete" :title="(complete ? pickedBlocked : t('files.stillLoading')) || undefined" @click="startPickedTool">{{ t('toolbox.start') }}</button>
      <button class="btn btn-sm btn-ghost" @click="dropPickedTool">{{ t('toolbox.cancel') }}</button>
    </div>

    <div v-if="loadError?.code === 'not_indexed'" class="card empty">
      <Icon name="database" :size="40" />
      <div class="title">{{ t('files.notIndexed') }}</div>
      <p v-if="job">{{ t('files.indexing') }}</p>
      <button v-else-if="canManage" class="btn btn-primary" @click="refreshFolder"><Icon name="refresh" />{{ t('files.indexNow') }}</button>
    </div>
    <div v-else-if="loadError?.code === 'not_found'" class="card empty">
      <Icon name="folder" :size="40" />
      <div class="title">{{ t('files.notInIndex') }}</div>
      <p>{{ t('files.notInIndexHint') }}</p>
      <button class="btn" @click="goUp"><Icon name="up" />{{ t('picker.up') }}</button>
    </div>
    <div v-else-if="loadError" class="card empty">
      <div class="title">{{ errorText(loadError) }}</div>
    </div>

    <div v-else-if="parent && !items.length && !loading" class="card empty">
      <Icon name="folder" :size="44" />
      <div class="title">{{ t('files.emptyFolder') }}</div>
      <p v-if="canWrite">{{ t('files.emptyHint') }}</p>
    </div>

    <template v-else-if="items.length && view === 'grid'">
      <div class="grid-bar">
        <label class="check"><input type="checkbox" :checked="allSelected" :disabled="!complete" @change="toggleAll" />{{ t('files.selectAll') }}</label>
        <span class="grow" />
        <select class="select" :value="sort" :aria-label="t('files.sortBy')" @change="setSort(($event.target as HTMLSelectElement).value as SortKey)">
          <option value="name">{{ t('common.name') }}</option>
          <option value="size">{{ t('common.size') }}</option>
          <option value="mtime">{{ t('common.modified') }}</option>
        </select>
        <button class="btn icon-btn" :title="order === 'asc' ? t('files.ascending') : t('files.descending')" @click="setSort(sort)">
          <Icon :name="order === 'asc' ? 'up' : 'down'" :size="16" />
        </button>
      </div>
      <div class="tiles">
        <div
          v-for="(entry, index) in visible"
          :key="entry.id"
          class="tile"
          :class="{ selected: selected.has(entry.path), 'menu-open': menu?.entry.path === entry.path }"
          :data-name="entry.name"
          @click="openTile($event, entry, index)"
          @contextmenu="openMenu($event, entry, index)"
        >
          <input type="checkbox" class="tile-check" :checked="selected.has(entry.path)" :disabled="!complete" :aria-label="entry.name" @click="toggle(entry, index, $event)" />
          <div class="tile-art"><FileIcon :entry="entry" :location-id="locationId" :size="entry.thumb ? 150 : 44" /></div>
          <router-link v-if="entry.kind === 'dir'" class="tile-name" :to="folderRoute(entry)" :title="entry.name">{{ entry.name }}</router-link>
          <a v-else-if="entry.kind === 'file'" class="tile-name" :href="downloadUrl(locationId, entry.path)" :title="entry.name" @click="openFile($event, entry)">{{ entry.name }}</a>
          <span v-else class="tile-name muted" :title="entry.name">{{ entry.name }}</span>
          <span class="tile-meta">
            <template v-if="entry.kind === 'dir'">{{ t('common.items', { n: formatCount((entry.files ?? 0) + (entry.dirs ?? 0)) }) }}</template>
            <template v-else>{{ formatSize(entry.size) }}</template>
          </span>
        </div>
      </div>
    </template>

    <div v-else-if="items.length" class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th class="col-check"><input type="checkbox" :checked="allSelected" :disabled="!complete" :aria-label="t('files.selected', { n: items.length })" @change="toggleAll" /></th>
            <th class="sortable" @click="setSort('name')">
              {{ t('common.name') }} <Icon v-if="sort === 'name'" :name="order === 'asc' ? 'up' : 'down'" :size="13" />
            </th>
            <th class="sortable num" @click="setSort('size')">
              {{ t('common.size') }} <Icon v-if="sort === 'size'" :name="order === 'asc' ? 'up' : 'down'" :size="13" />
            </th>
            <th class="num hide-narrow">{{ t('locations.contents') }}</th>
            <th class="sortable hide-narrow" @click="setSort('mtime')">
              {{ t('common.modified') }} <Icon v-if="sort === 'mtime'" :name="order === 'asc' ? 'up' : 'down'" :size="13" />
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(entry, index) in visible"
            :key="entry.id"
            :class="{ selected: selected.has(entry.path), 'menu-open': menu?.entry.path === entry.path }"
            :data-name="entry.name"
            @contextmenu="openMenu($event, entry, index)"
          >
            <td class="col-check">
              <input type="checkbox" :checked="selected.has(entry.path)" :disabled="!complete" :aria-label="entry.name" @click="toggle(entry, index, $event)" />
            </td>
            <td>
              <div class="name-cell">
                <template v-if="entry.kind === 'dir'">
                  <Icon name="folder" class="icon-folder" />
                  <router-link class="name" :to="folderRoute(entry)">{{ entry.name }}</router-link>
                  <Icon v-if="starredHere.has(entry.path)" name="star" :size="13" class="starred star-mark" :title="t('nav.favorites')" />
                </template>
                <template v-else-if="entry.kind === 'file'">
                  <FileIcon :entry="entry" :location-id="locationId" :size="entry.thumb ? 28 : 18" class="icon-file" />
                  <a class="name" :href="downloadUrl(locationId, entry.path)" @click="openFile($event, entry)">{{ entry.name }}</a>
                  <Icon v-if="starredHere.has(entry.path)" name="star" :size="13" class="starred star-mark" :title="t('nav.favorites')" />
                </template>
                <template v-else>
                  <Icon name="link" class="icon-file" />
                  <span class="name muted">{{ entry.name }}</span>
                  <span class="badge">{{ entry.kind === 'symlink' ? t('files.link') : entry.kind }}</span>
                </template>
              </div>
            </td>
            <td class="num">{{ formatSize(entry.size) }}</td>
            <td class="num hide-narrow muted">
              <template v-if="entry.kind === 'dir'">{{ t('common.items', { n: formatCount((entry.files ?? 0) + (entry.dirs ?? 0)) }) }}</template>
            </td>
            <td class="hide-narrow muted nowrap">{{ formatDate(entry.mtime) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div ref="sentinel" style="height: 1px" />
  </section>

  <ArchiveModal
    v-if="archiveOpen"
    :location-id="locationId"
    :entry="archiveOpen"
    :can-extract="canWrite"
    @close="archiveOpen = null"
    @extract="(picked: string[]) => { extractPicked = picked; extracting = archiveOpen; archiveOpen = null }"
    @clean="cleaning = archiveOpen; archiveOpen = null"
    @convert="converting = archiveOpen; archiveOpen = null"
    @remove="(entries: string[]) => { archiveRemove = { entry: archiveOpen!, entries }; archiveOpen = null }"
    @rename="(path: string, isDir: boolean) => { archiveRename = { entry: archiveOpen!, path, isDir }; archiveOpen = null }"
  />
  <ConfirmDialog
    v-if="archiveRemove"
    :title="t('archive.removeTicked')"
    :message="t('archive.confirmRemove', { n: archiveRemove.entries.length, name: archiveRemove.entry.name })"
    :hint="t('archive.confirmRemoveHint')"
    :confirm-text="t('archive.removeTicked')"
    danger
    :action="() => removeTicked(archiveRemove!.entry, archiveRemove!.entries)"
    @close="archiveRemove = null"
  />
  <PromptDialog
    v-if="archiveRename"
    :title="t('archive.renameInside', { name: archiveRename.entry.name })"
    :label="t('files.newName')"
    :initial="archiveRename.path.split('/').pop()"
    :select-stem="!archiveRename.isDir"
    :action="(name: string) => renameInside(archiveRename!, name)"
    @close="archiveRename = null"
  />
  <PromptDialog
    v-if="pickingByType"
    :title="t('files.selectByType')"
    :label="t('files.selectByTypeLabel')"
    :initial="pickTypesInitial"
    :submit-text="t('files.selectByTypeStart')"
    :action="selectByType"
    @close="pickingByType = false"
  />
  <ConvertArchiveDialog
    v-if="converting"
    :location-id="locationId"
    :entry="converting"
    :action="startConvert"
    @close="converting = null"
  />
  <AddToArchiveDialog
    v-if="adding"
    :entries="adding"
    :archives="archivesHere"
    :action="(options: AddOptions) => startEdit(options.archive, { add: adding!.map((e) => e.path), add_to: options.addTo, on_conflict: options.onConflict })"
    @close="adding = null"
  />
  <ExtractDialog
    v-if="extracting"
    :location-id="locationId"
    :entry="extracting"
    :picked="extractPicked"
    :action="(options: ExtractOptions) => startExtract(extracting!, options)"
    @close="extracting = null"
  />
  <ArchiveCleanDialog
    v-if="cleaning"
    :location-id="locationId"
    :entry="cleaning"
    :action="(options: CleanOptions) => startClean(cleaning!, options)"
    @close="cleaning = null"
  />
  <PackDialog
    v-if="packing"
    :entries="packing"
    :folder-name="path.split('/').pop() || location?.name || ''"
    :action="(options: PackOptions) => startPack(packing!, options)"
    @close="packing = null"
  />
  <TextToolsDialog
    v-if="merging"
    :location-id="locationId"
    :entries="merging"
    :folder="path"
    :left-out="mergingLeftOut"
    :start="textStart"
    :action="startText"
    @close="merging = null"
  />
  <PreviewModal
    v-if="previewing !== null && previewing >= 0"
    :location-id="locationId"
    :entries="files"
    :start="previewing"
    :can-edit="canWrite"
    @close="previewing = null"
    @edit="edit"
  />
  <TextEditor v-if="editing" :location-id="locationId" :path="editing" @close="closeEditor" />
  <BatchRenameDialog
    v-if="dialog === 'batchRename'"
    :location-id="locationId"
    :entries="selectedEntries"
    :siblings="items.map((e) => e.name)"
    @done="renamedMany"
    @close="dialog = null"
  />
  <PromptDialog
    v-if="dialog === 'newFile'"
    :title="t('files.newFile')"
    :label="t('files.fileName')"
    initial="untitled.txt"
    select-stem
    :submit-text="t('common.create')"
    :action="createFile"
    @close="dialog = null"
  />
  <PromptDialog
    v-if="dialog === 'newFolder'"
    :title="t('files.newFolder')"
    :label="t('files.folderName')"
    :submit-text="t('common.create')"
    :action="createFolder"
    @close="dialog = null"
  />
  <PromptDialog
    v-if="dialog === 'rename' && renaming"
    :title="t('files.rename')"
    :label="t('files.newName')"
    :initial="renaming.name"
    :select-stem="renaming.kind !== 'dir'"
    :action="rename"
    @close="dialog = null; renaming = null"
  />
  <FolderPicker
    v-if="(dialog === 'move' || dialog === 'copy') && location"
    :location-id="locationId"
    :start="path"
    :paths="[...selected]"
    :mode="dialog"
    :action="dialog === 'copy' ? copy : move"
    @close="dialog = null"
  />
  <ConfirmDialog
    v-if="dialog === 'trash'"
    :title="t('files.trash')"
    :message="t('files.confirmTrash', { n: selected.size })"
    :hint="t('files.confirmTrashHint')"
    :confirm-text="t('files.trash')"
    danger
    :action="trash"
    @close="dialog = null"
  />
  <ShareDialog
    v-if="sharing"
    :location-id="locationId"
    :path="sharing.path"
    :name="sharing.name"
    :is-dir="sharing.kind === 'dir'"
    :can-write="canWrite"
    @close="sharing = null"
  />
  <ContextMenu
    v-if="menu"
    :x="menu.x"
    :y="menu.y"
    :items="menuItems"
    :label="t('files.menu', { name: menu.entry.name })"
    :heading="menuHeading"
    @pick="pickMenu"
    @close="menu = null"
  />
  <div v-if="dragging" class="sr-only" aria-live="polite">{{ t('files.dropHere') }}</div>
</template>

<style scoped>
.bar-actions {
  display: contents;
}
.tool-banner {
  display: flex;
  flex-direction: row;
  gap: 10px;
  align-items: center;
  padding: 10px 14px;
  margin-bottom: 12px;
  background: var(--info-soft);
  color: var(--info);
  border-radius: var(--radius);
}
.tool-banner .grow { flex: 1; }
</style>
