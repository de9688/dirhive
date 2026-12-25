<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<!-- How the merge and the structure tool save their result: one file or each on its own,
     by line length, and what becomes of the originals. -->
<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { addSuffix, byLengthPreview, byLengthProblem, type OutputForm } from '../byLength'
import { t } from '../i18n'

const props = defineProps<{
  form: OutputForm
  id: string
  /** The one file chosen, or null for several. */
  single: string | null
  /** A chosen file's name, for the examples. */
  sample: string
  suffix: string
  /** Some lines or columns may not be written, so the originals hold more than the result. */
  drops: boolean
  /** The length counted is that of the columns written. */
  columns?: boolean
  matchedOnly?: boolean
}>()
const form = computed(() => props.form)
const choices = computed(() => [
  { value: 'one' as const, label: t(props.single ? 'output.copy' : 'output.one'), hint: t(props.form.trashSources ? 'output.here' : props.single ? 'output.copyHint' : 'output.oneHint') },
  ...(props.single ? [] : [{ value: 'new' as const, label: t('output.each'), hint: t('output.eachHint', { name: addSuffix(props.sample, props.suffix, '.txt') }) }]),
  { value: 'replace' as const, label: t(props.single ? 'output.replaceOne' : 'output.replace'), hint: t('output.replaceHint') },
])
const problem = computed(() => byLengthProblem(props.form))
const warns = computed(() => props.drops && (props.form.output === 'replace' || (props.form.output === 'one' && props.form.trashSources)))
const warning = ref<HTMLElement | null>(null)
// It appears at the end of the dialog, often below what is in view.
watch(warns, async (on) => { if (on) { await nextTick(); warning.value?.scrollIntoView({ block: 'nearest' }) } })
const id = (what: string) => `${props.id}-${what}`
</script>

<template>
  <section class="tt-group">
    <h3 :id="id('title')">{{ t(matchedOnly ? 'output.matched' : 'output.title') }}</h3>
    <div class="tt-choices" role="radiogroup" :aria-labelledby="id('title')">
      <label v-for="c in choices" :key="c.value" class="tt-check">
        <input v-model="form.output" type="radio" :name="id('output')" :value="c.value" />
        <span>{{ c.label }}<small>{{ form.byLength && c.value !== 'one' ? t(c.value === 'new' ? 'output.eachLengthHint' : 'output.replaceLengthHint') : c.hint }}</small></span>
      </label>
    </div>
    <div v-if="form.output === 'one'" class="tt-opt">
      <label :for="id('name')">{{ t('merge.name') }}</label>
      <input :id="id('name')" v-model="form.name" class="input" autocomplete="off" spellcheck="false" />
    </div>
    <label class="tt-check">
      <input v-model="form.byLength" type="checkbox" />
      <span>{{ t('byLength.label') }}<small>{{ t(columns ? 'byLength.columnsHint' : 'byLength.hint') }}</small></span>
    </label>
    <div v-if="form.byLength" class="tt-sub">
      <div class="tt-row">
        <span class="label">{{ t('byLength.range') }}</span>
        <input v-model="form.minLength" type="number" min="0" class="input tt-short" :class="{ invalid: problem }" :placeholder="t('textTools.min')" :aria-label="t('textTools.min')" />
        <span class="muted">–</span>
        <input v-model="form.maxLength" type="number" min="0" class="input tt-short" :class="{ invalid: problem }" :placeholder="t('textTools.max')" :aria-label="t('textTools.max')" />
        <span class="muted">{{ t(form.output === 'one' ? 'byLength.optional' : 'textTools.chars') }}</span>
      </div>
      <p v-if="problem" class="error-text">{{ problem }}</p>
      <p v-else class="tt-note">{{ byLengthPreview(form, sample) }}</p>
    </div>
    <label v-if="form.output === 'one'" class="tt-check">
      <input v-model="form.trashSources" type="checkbox" />
      <span>{{ t(single ? 'output.trashOne' : 'output.trash') }}<small>{{ t('output.trashHint') }}</small></span>
    </label>
    <p v-if="warns" ref="warning" class="tt-warn" role="status">{{ t('output.dropsWarning') }}</p>
  </section>
</template>
