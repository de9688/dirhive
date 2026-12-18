// SPDX-License-Identifier: AGPL-3.0-only
import { reactive } from 'vue'
import { errorText } from './i18n'

export interface Toast {
  id: number
  text: string
  kind: 'info' | 'success' | 'error'
}

export const toasts = reactive<Toast[]>([])
let nextId = 1

export function notify(text: string, kind: Toast['kind'] = 'info', ms = 4000): void {
  const id = nextId++
  toasts.push({ id, text, kind })
  window.setTimeout(() => dismiss(id), ms)
}

export function notifyError(error: unknown): void {
  notify(errorText(error), 'error', 7000)
}

export function dismiss(id: number): void {
  const i = toasts.findIndex((t) => t.id === id)
  if (i >= 0) toasts.splice(i, 1)
}
