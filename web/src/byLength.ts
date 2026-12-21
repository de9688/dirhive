// SPDX-License-Identifier: AGPL-3.0-only
// A file for each line length, as the merge and the structure tool offer it.
import { t } from './i18n'

export interface OutputForm {
  output: 'one' | 'new' | 'replace'
  name: string
  byLength: boolean
  minLength: string | number
  maxLength: string | number
  trashSources: boolean
}

export const MAX_SPAN = 100 // as the server: every file on its own needs a length range, at most this wide
const MAX_LENGTHS = 200 // as the server: more lengths than this share the "other lengths" file

export const lengthOf = (v: string | number) => (v === '' || v === null ? null : Number(v))

/** "list.txt" and " (tidy)" to "list (tidy).txt"; a name without an extension gets ``ext``. */
export function addSuffix(name: string, suffix: string, ext = ''): string {
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(0, dot) + suffix + name.slice(dot) : name + suffix + ext
}

/** What is wrong with the length range for a file per length, or ''. */
export function byLengthProblem(form: OutputForm): string {
  if (!form.byLength) return ''
  const [low, high] = [lengthOf(form.minLength), lengthOf(form.maxLength)]
  if (low !== null && high !== null && low > high) return t('byLength.order')
  if (form.output === 'one') return ''
  if (low === null || high === null) return t('byLength.needsRange')
  return high - low > MAX_SPAN ? t('byLength.tooWide', { n: MAX_SPAN }) : ''
}

/** The files that will be made, in words. ``sample``: a chosen file, when each is split on its own. */
export function byLengthPreview(form: OutputForm, sample: string): string {
  const base = form.output === 'one' ? form.name.trim() : sample
  const file = (n: number) => addSuffix(base, t('byLength.suffix', { n }))
  const other = addSuffix(base, t('byLength.otherSuffix'))
  const [low, high] = [lengthOf(form.minLength), lengthOf(form.maxLength)]
  const parts: string[] = []
  if (low !== null && high !== null) {
    const files = high - low < 3
      ? Array.from({ length: high - low + 1 }, (_, i) => file(low + i)).join(t('byLength.comma'))
      : `${file(low)}${t('byLength.comma')}${file(low + 1)} … ${file(high)}`
    parts.push(t('byLength.files', { files }))
  } else parts.push(t('byLength.every', { file: file(low ?? (high !== null ? Math.min(8, high) : 8)) }))
  if (low !== null || high !== null) parts.push(t('byLength.others', { other }))
  if (low === null || high === null || high - low >= MAX_LENGTHS) parts.push(t('byLength.most', { n: MAX_LENGTHS, other }))
  return parts.join(t('byLength.space'))
}

export const byLengthBody = () => ({
  by_length: true, length_suffix: t('byLength.suffix', { n: '{n}' }), other_suffix: t('byLength.otherSuffix'), headers: false,
})
