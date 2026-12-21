<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- A separator and some column numbers ("1", "1,3", "2-4"), as the text tools take them. -->
<script setup lang="ts">
import { t } from '../i18n'

export interface Columns { separator: string; fields: string }

const SEPARATORS = [':', '：', '----', '\t', ',', '，', ';', '；', '|', ' ']
const label = (s: string) => (s === '\t' ? 'Tab' : s === ' ' ? t('textTools.space') : s)
const model = defineModel<Columns>({ required: true })
defineProps<{ name?: string }>()
</script>

<template>
  <span class="tt-row">
    <span v-if="name" class="muted">{{ name }}</span>
    <select v-model="model.separator" class="select" style="width: auto" :aria-label="t('textTools.separator')">
      <option v-for="s in SEPARATORS" :key="s" :value="s">{{ label(s) }}</option>
    </select>
    <input v-model="model.fields" class="input tt-short" placeholder="1" :aria-label="t('merge.keyFields')" />
    <span class="muted">{{ t('merge.keyFieldsUnit') }}</span>
  </span>
</template>
