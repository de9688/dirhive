// SPDX-License-Identifier: AGPL-3.0-only
// Follow a job until it ends. Polling for now; server-sent events are planned.
import { reactive } from 'vue'
import { api, ApiError } from './api'
import { formatCount, formatDuration, formatSize } from './format'
import { errorText, t } from './i18n'
import { notify } from './toast'
import type { AppendResult, CleanResult, CompareResult, ConvertResult, EditResult, ExtractResult, Job, JoinResult, MergeResult, PackResult, SplitResult, TransferResult } from './types'

export const FINISHED = new Set(['succeeded', 'failed', 'cancelled'])

export function followJob(id: number, onUpdate: (job: Job) => void, everyMs = 2000): () => void {
  let stopped = false
  let timer = 0
  const tick = async () => {
    if (stopped) return
    try {
      const job = await api.get<Job>(`/jobs/${id}`)
      if (stopped) return
      onUpdate(job)
      if (FINISHED.has(job.state)) return
    } catch {
      // try again on the next tick
    }
    timer = window.setTimeout(tick, everyMs)
  }
  void tick()
  return () => {
    stopped = true
    window.clearTimeout(timer)
  }
}

/** The preparation phases count files, before byte progress starts. */
export function structureProgress(job: Job): string {
  if (job.kind !== 'text_merge' || job.state !== 'running') return ''
  const phase = /^(structure|move) (\d+\/\d+)$/.exec(job.progress.message)
  if (!phase) return ''
  return t(phase[1] === 'move' ? 'merge.movingFiles' : 'merge.checkingFiles', { progress: phase[2] })
}

export function movedFiles(job: Job): { path: string; text: string } | null {
  if (job.kind !== 'text_merge' || !FINISHED.has(job.state)) return null
  const r = job.result as MergeResult | null
  if (!r?.moved_count || !r.unmatched_folder) return null
  return { path: r.unmatched_folder, text: t('merge.moved', { n: formatCount(r.moved_count), path: r.unmatched_folder }) }
}

export function jobProgress(job: Job): number | null {
  if (structureProgress(job)) return null
  const { done, total } = job.progress
  return done !== null && total ? Math.min(100, Math.round((100 * done) / total)) : null
}

// How far each running job was when the page heard of it, over the last minute: its speed
// now, which says more about the time left than the average since it started.
const heard = new Map<number, { at: number; done: number }[]>()
const PACE_MS = 60_000

export function noteProgress(job: Job): void {
  const { done } = job.progress
  if (job.state !== 'running' || done === null) {
    heard.delete(job.id)
    return
  }
  const now = Date.now()
  let points = heard.get(job.id) ?? []
  if (points.length && done < points[points.length - 1].done) points = [] // it began again
  points = points.filter((p) => now - p.at < PACE_MS)
  points.push({ at: now, done })
  heard.set(job.id, points)
}

/** "3.6 GB / 922 GB · 150 MB/s · about 1h 44m left" for a job that goes through text. */
export function jobPace(job: Job): string {
  const { done, total } = job.progress
  if (job.state !== 'running' || done === null || !total || done >= total || !job.kind.startsWith('text_')) return ''
  const parts = [t('jobs.amount', { done: formatSize(done), total: formatSize(total) })]
  const points = heard.get(job.id) ?? []
  const first = points[0]
  const last = points[points.length - 1]
  if (first && last.at - first.at >= 8000 && last.done > first.done) {
    const speed = (last.done - first.done) / ((last.at - first.at) / 1000)
    parts.push(t('jobs.speed', { speed: formatSize(speed) }), t('jobs.timeLeft', { time: formatDuration((total - done) / speed) }))
  }
  return parts.join(' · ')
}

// -- copies and moves running in the background ---------------------------------------

export const transfers = reactive({ items: [] as Job[] })
const transferListeners = new Set<(job: Job) => void>()

/** Called once when a tracked transfer ends. */
export function onTransferEnd(listener: (job: Job) => void): () => void {
  transferListeners.add(listener)
  return () => transferListeners.delete(listener)
}

export function trackTransfer(job: Job): void {
  if (transfers.items.some((j) => j.id === job.id)) return
  transfers.items.push(job)
  followJob(job.id, (update) => {
    const i = transfers.items.findIndex((j) => j.id === update.id)
    if (i >= 0) transfers.items[i] = update
    if (!FINISHED.has(update.state)) return
    announce(update)
    transferListeners.forEach((listener) => listener(update))
    window.setTimeout(() => {
      transfers.items = transfers.items.filter((j) => j.id !== update.id)
    }, 1500)
  }, 1000)
}

/** Why a job failed, in the reader's language when the job saved an error code. */
export function jobError(job: Job): string {
  const saved = (job.result as ExtractResult | null)?.error
  return saved ? errorText(new ApiError(0, saved.code, saved.message)) : job.error ?? ''
}

function announceExtract(job: Job): void {
  const r = job.result as ExtractResult | null
  if (job.state === 'failed') {
    notify(`${t('archive.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('archive.extracted', { n: r?.files ?? 0, target: r?.target || '/' }), 'success')
  if (r?.skipped_count) notify(t('archive.skipped', { n: r.skipped_count }), 'info', 8000)
  if (r?.kept_existing_count) notify(t('archive.keptExisting', { n: r.kept_existing_count }), 'info', 8000)
  if (r?.replaced_count) notify(t('archive.replacedToTrash', { n: r.replaced_count }), 'info', 8000)
  if (r?.trashed?.length) notify(t('archive.sourceTrashed', { n: r.trashed.length }), 'info', 8000)
  if (r?.source_kept) notify(t('archive.sourceKept'), 'info', 8000)
  if (r?.nested?.extracted) notify(t('archive.nestedDone', { n: r.nested.extracted }), 'info', 8000)
  if (r?.nested?.skipped_count) notify(t('archive.nestedSkipped', { n: r.nested.skipped_count }), 'info', 8000)
}

function announceConvert(job: Job): void {
  const r = job.result as ConvertResult | null
  if (job.state === 'failed') {
    notify(`${t('convert.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  const values = { path: r?.path ?? '', n: formatCount(r?.files ?? 0), size: formatSize(r?.new_size ?? 0), count: formatCount(r?.volumes ?? 0) }
  notify(t(r?.volumes ? 'convert.doneVolumes' : 'convert.done', values), 'success', 8000)
  if (r?.damaged_count) {
    const names = (r.damaged ?? []).slice(0, 3).map(([name]) => name).join('、')
    notify(t('convert.damaged', { n: formatCount(r.damaged_count), names }), 'info', 12000)
  }
}

function announceEdit(job: Job): void {
  const r = job.result as EditResult | null
  if (job.state === 'failed') {
    notify(`${t('archiveEdit.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('archiveEdit.done', { path: r?.path ?? '', renamed: formatCount(r?.renamed ?? 0), added: formatCount(r?.added ?? 0) }), 'success', 8000)
  if (r?.left_alone_count) notify(t('archive.keptExisting', { n: r.left_alone_count }), 'info', 8000)
}

function announceClean(job: Job): void {
  const r = job.result as CleanResult | null
  if (job.state === 'failed') {
    notify(`${t('clean.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('clean.done', { n: r?.removed ?? 0, old: formatSize(r?.old_size ?? 0), new: formatSize(r?.new_size ?? 0) }), 'success', 8000)
  if (r?.converted) notify(t('clean.converted', { path: r.path ?? '' }), 'info', 8000)
}

function announceMerge(job: Job): void {
  const r = job.result as MergeResult | null
  if (job.state === 'failed') {
    notify(`${t('merge.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  const counts = { path: r?.path ?? '', n: formatCount(r?.files ?? 0), lines: formatCount(r?.lines_out ?? 0), duplicates: formatCount(r?.duplicates ?? 0) }
  const made = formatCount(r?.length_files ?? r?.lengths?.length ?? 0)
  if (job.params.by_length) notify(t(r?.each ? 'merge.doneEachLengths' : 'merge.doneLengths', { ...counts, made }), 'success', 8000)
  else notify(t(r?.each ? 'merge.doneEach' : 'merge.done', counts), 'success', 8000)
  if (job.params.trash_sources && r) {
    if (r.trashed) notify(t('merge.trashed', { n: formatCount(r.trashed) }), 'success', 8000)
    if (r.trash_left) notify(t('merge.trashLeft', { n: formatCount(r.trash_left) }), 'info', 9000)
  }
  if (r?.rest_path) notify(t('merge.lengthRestDone', { path: r.rest_path, n: formatCount(r.rest_lines ?? 0) }), 'info', 8000)
  if (r?.structure) notify(t('merge.structureOut', { n: formatCount(r.structure) }), 'info', 8000)
  if (r?.invalid) notify(t(job.params.check?.keep === 'invalid' ? 'merge.invalidKept' : 'merge.invalid', { n: formatCount(r.invalid) }), 'info', 8000)
  if (r?.skipped_count) {
    // Files left out for having no line of the structure (or none left): their own message.
    const why = r.skipped_why ?? {}
    const noFit = (why.no_line_fit ?? 0) + (why.no_structure ?? 0)
    const empty = why.empty ?? 0
    const rest = r.skipped_count - noFit - empty
    if (noFit) notify(t('merge.skippedNoFit', { n: noFit }), 'info', 9000)
    if (empty) notify(t('merge.skippedEmpty', { n: empty }), 'info', 9000)
    if (rest > 0) notify(t('merge.skipped', { n: rest }), 'info', 8000)
  }
}

function announcePack(job: Job): void {
  const r = job.result as PackResult | null
  if (job.state === 'failed') {
    notify(`${t('pack.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('pack.done', { path: r?.path ?? '', n: formatCount(r?.files ?? 0), size: formatSize(r?.size ?? 0) }), 'success', 8000)
  if (r?.skipped_count) notify(t('pack.skipped', { n: r.skipped_count }), 'info', 8000)
}

function announceSplit(job: Job): void {
  const r = job.result as SplitResult | null
  if (job.state === 'failed') {
    notify(`${t('split.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('split.done', { path: r?.path ?? '', n: formatCount(r?.files ?? 0) }), 'success', 8000)
}

function announceCompare(job: Job): void {
  const r = job.result as CompareResult | null
  if (job.state === 'failed') {
    notify(`${t('compare.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('compare.done', { path: r?.path ?? '', lines: formatCount(r?.lines_out ?? 0) }), 'success', 8000)
}

function announceJoin(job: Job): void {
  const r = job.result as JoinResult | null
  if (job.state === 'failed') {
    notify(`${t('join.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t('join.done', { path: r?.path ?? '', lines: formatCount(r?.lines_out ?? 0), matched: formatCount(r?.matched ?? 0) }), 'success', 8000)
}

function announceAppend(job: Job): void {
  const r = job.result as AppendResult | null
  if (job.state === 'failed') {
    notify(`${t('append.failed')}: ${jobError(job)}`, 'error', 9000)
    return
  }
  notify(t(r?.added ? 'append.done' : 'append.nothing', { path: r?.path ?? '', n: formatCount(r?.added ?? 0), already: formatCount(r?.already ?? 0) }), 'success', 8000)
}

export async function cancelJob(id: number): Promise<void> {
  await api.post(`/jobs/${id}/cancel`)
}

function announce(job: Job): void {
  const moved = movedFiles(job)
  if (moved) notify(moved.text, 'info', 12000)
  if (job.state === 'cancelled') {
    notify(t('files.transferCancelled'), 'info', 6000)
    return
  }
  if (job.kind === 'extract') {
    announceExtract(job)
    return
  }
  if (job.kind === 'archive_clean') {
    announceClean(job)
    return
  }
  if (job.kind === 'text_merge') {
    announceMerge(job)
    return
  }
  if (job.kind === 'text_split') {
    announceSplit(job)
    return
  }
  if (job.kind === 'archive_create') {
    announcePack(job)
    return
  }
  if (job.kind === 'archive_edit') {
    announceEdit(job)
    return
  }
  if (job.kind === 'archive_convert') {
    announceConvert(job)
    return
  }
  if (job.kind === 'text_compare') {
    announceCompare(job)
    return
  }
  if (job.kind === 'text_join') {
    announceJoin(job)
    return
  }
  if (job.kind === 'text_append') {
    announceAppend(job)
    return
  }
  const r = job.result as TransferResult | null
  const done = r?.done ?? 0
  if (done) {
    let text = t(r?.op === 'move' ? 'files.moved' : 'files.copied', { n: done })
    if (r?.bytes) text += ` (${formatSize(r.bytes)})`
    if (r?.skipped) text += ` · ${t('files.transferSkipped', { n: r.skipped })}`
    notify(text, 'success')
  } else if (r?.skipped && !r.failed) {
    notify(t('files.transferSkipped', { n: r.skipped }), 'info')
  }
  const failed = r?.items.filter((i) => i.state === 'failed') ?? []
  if (failed.length) {
    const first = failed[0]
    const why = errorText(new ApiError(0, first.error?.code ?? 'error', first.error?.message ?? ''))
    notify(t('files.someFailed', { n: failed.length, first: `${first.path}: ${why}` }), 'error', 9000)
  } else if (job.state === 'failed') {
    notify(`${t('jobs.state.failed')}: ${job.error}`, 'error', 9000)
  }
}
