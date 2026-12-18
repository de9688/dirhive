<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../../api'
import ConfirmDialog from '../../components/ConfirmDialog.vue'
import Icon from '../../components/Icon.vue'
import Modal from '../../components/Modal.vue'
import { formatDate } from '../../format'
import { errorText, t } from '../../i18n'
import { localText, plugins } from '../../plugins'
import { refreshLocations, session } from '../../session'
import { notify, notifyError } from '../../toast'
import type { Access, Grant, User } from '../../types'

const users = ref<User[]>([])
const editing = ref<(User & { grants: Grant[] }) | null>(null)
const isNew = ref(false)
const form = ref({ username: '', display_name: '', password: '', is_admin: false, is_active: true })
const levels = ref<Record<number, Access | ''>>({})
const perms = ref<string[]>([])
const declared = computed(() =>
  plugins.items.flatMap((p) => p.permissions.map((perm) => ({ ...perm, plugin: localText(p.title) }))),
)
const error = ref('')
const busy = ref(false)
const confirming = ref<null | 'reset2fa' | 'signOut'>(null)

async function resetTwoFactor() {
  if (!editing.value) return
  const user = await api.post<User>(`/users/${editing.value.id}/2fa/reset`)
  editing.value = { ...editing.value, two_factor: user.two_factor }
  notify(t('users.twoFactorReset'), 'success')
  await load()
}

async function signOutEverywhere() {
  if (!editing.value) return
  const result = await api.post<{ ended: number }>(`/users/${editing.value.id}/sign-out`)
  notify(t('devices.endedOthers', { n: result.ended }), 'success')
}

async function load() {
  try {
    users.value = (await api.get<{ items: User[] }>('/users')).items
  } catch (e) {
    notifyError(e)
  }
}

function startNew() {
  isNew.value = true
  editing.value = { id: 0, username: '', display_name: '', is_admin: false, is_active: true, created_at: '', grants: [], permissions: [] }
  perms.value = []
  form.value = { username: '', display_name: '', password: '', is_admin: false, is_active: true }
  levels.value = {}
  fillLevels()
  error.value = ''
}

async function startEdit(user: User) {
  try {
    const full = await api.get<User & { grants: Grant[] }>(`/users/${user.id}`)
    isNew.value = false
    editing.value = full
    form.value = { username: full.username, display_name: full.display_name, password: '', is_admin: full.is_admin, is_active: full.is_active }
    levels.value = Object.fromEntries(full.grants.map((g) => [g.location_id, g.level]))
    perms.value = [...full.permissions]
    fillLevels()
    error.value = ''
  } catch (e) {
    notifyError(e)
  }
}

function fillLevels() {
  for (const loc of session.locations) levels.value[loc.id] ??= ''
}

async function save() {
  if (!editing.value) return
  busy.value = true
  error.value = ''
  try {
    let id = editing.value.id
    if (isNew.value) {
      const created = await api.post<User>('/users', {
        username: form.value.username.trim(), display_name: form.value.display_name.trim(),
        password: form.value.password, is_admin: form.value.is_admin,
      })
      id = created.id
      if (perms.value.length && !form.value.is_admin) await api.patch(`/users/${id}`, { permissions: perms.value })
    } else {
      await api.patch(`/users/${id}`, {
        display_name: form.value.display_name.trim(), is_admin: form.value.is_admin, is_active: form.value.is_active,
        ...(form.value.password ? { password: form.value.password } : {}),
        ...(declared.value.length && !form.value.is_admin ? { permissions: perms.value.filter((p) => declared.value.some((d) => d.name === p)) } : {}),
      })
    }
    // Only send the grants that changed.
    const before = Object.fromEntries((editing.value.grants ?? []).map((g) => [g.location_id, g.level]))
    for (const loc of session.locations) {
      const level = levels.value[loc.id] || null
      if ((before[loc.id] ?? null) !== level) await api.put(`/users/${id}/grants/${loc.id}`, { level })
    }
    notify(t(isNew.value ? 'users.created' : 'users.saved'), 'success')
    editing.value = null
    await load()
    if (id === session.user?.id) await refreshLocations()
  } catch (e) {
    error.value = errorText(e)
  } finally {
    busy.value = false
  }
}

onMounted(async () => {
  await Promise.all([load(), refreshLocations()])
})
</script>

<template>
  <header class="topbar">
    <h1 class="grow">{{ t('users.title') }}</h1>
    <button class="btn btn-primary" @click="startNew"><Icon name="plus" :size="17" />{{ t('users.new') }}</button>
  </header>
  <section class="content">
    <div class="table-wrap">
      <table class="table">
        <thead>
          <tr>
            <th>{{ t('users.username') }}</th>
            <th class="hide-narrow">{{ t('users.displayName') }}</th>
            <th>{{ t('account.role') }}</th>
            <th class="hide-narrow">{{ t('common.created') }}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          <tr v-for="user in users" :key="user.id">
            <td>
              <div class="name-cell">
                <span class="avatar" style="width: 26px; height: 26px; font-size: 12px">{{ user.username.slice(0, 1).toUpperCase() }}</span>
                <span class="name">{{ user.username }}</span>
              </div>
            </td>
            <td class="hide-narrow muted">{{ user.display_name }}</td>
            <td>
              <span v-if="user.is_admin" class="badge accent">{{ t('account.admin') }}</span>
              <span v-else class="badge">{{ t('account.user') }}</span>
              <span v-if="!user.is_active" class="badge bad" style="margin-left: 6px">{{ t('users.inactive') }}</span>
              <span v-if="user.two_factor" class="badge ok" style="margin-left: 6px" :title="t('twofa.title')"><Icon name="lock" :size="12" />{{ t('users.twoFactorOn') }}</span>
            </td>
            <td class="hide-narrow muted nowrap">{{ formatDate(user.created_at) }}</td>
            <td style="text-align: right"><button class="btn btn-sm" @click="startEdit(user)"><Icon name="edit" :size="15" />{{ t('common.edit') }}</button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>

  <Modal v-if="editing" :title="isNew ? t('users.new') : editing.username" wide @close="editing = null">
    <form id="user-form" class="stack" @submit.prevent="save">
      <div v-if="isNew" class="field">
        <label for="u-name">{{ t('users.username') }}</label>
        <input id="u-name" v-model="form.username" class="input" pattern="[a-z0-9][a-z0-9_.\-]{0,63}" autocomplete="off" required />
        <span class="hint">{{ t('users.usernameHint') }}</span>
      </div>
      <div class="field">
        <label for="u-display">{{ t('users.displayName') }}</label>
        <input id="u-display" v-model="form.display_name" class="input" maxlength="128" />
      </div>
      <div class="field">
        <label for="u-pass">{{ isNew ? t('users.password') : t('users.resetPassword') }}</label>
        <input id="u-pass" v-model="form.password" class="input" type="password" autocomplete="new-password" minlength="10" :required="isNew" />
        <span class="hint">{{ isNew ? t('account.passwordHint') : t('users.resetPasswordHint') }}</span>
      </div>
      <label class="check"><input v-model="form.is_admin" type="checkbox" />{{ t('users.isAdmin') }}</label>
      <label v-if="!isNew" class="check"><input v-model="form.is_active" type="checkbox" />{{ t('users.isActive') }}</label>
      <div v-if="!isNew" class="field">
        <span class="label">{{ t('users.security') }}</span>
        <div class="row" style="flex-wrap: wrap">
          <span class="muted grow">{{ editing.two_factor ? t('users.twoFactorIsOn') : t('users.twoFactorIsOff') }}</span>
          <button v-if="editing.two_factor" class="btn btn-sm" type="button" @click="confirming = 'reset2fa'">{{ t('users.resetTwoFactor') }}</button>
          <button class="btn btn-sm" type="button" @click="confirming = 'signOut'">{{ t('users.signOutEverywhere') }}</button>
        </div>
      </div>
      <div class="field">
        <span class="label">{{ t('users.access') }}</span>
        <p v-if="form.is_admin" class="hint" style="margin: 0">{{ t('users.adminAccess') }}</p>
        <div v-else class="table-wrap">
          <table class="table">
            <tbody>
              <tr v-for="loc in session.locations" :key="loc.id">
                <td>{{ loc.name }}</td>
                <td style="width: 160px">
                  <select v-model="levels[loc.id]" class="select">
                    <option value="">{{ t('users.noAccess') }}</option>
                    <option value="read">{{ t('access.read') }}</option>
                    <option value="write">{{ t('access.write') }}</option>
                    <option value="manage">{{ t('access.manage') }}</option>
                  </select>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div v-if="declared.length" class="field">
        <span class="label">{{ t('users.permissions') }}</span>
        <p v-if="form.is_admin" class="hint" style="margin: 0">{{ t('users.adminPermissions') }}</p>
        <template v-else>
          <label v-for="perm in declared" :key="perm.name" class="check">
            <input v-model="perms" type="checkbox" :value="perm.name" />
            <span>{{ localText(perm.description) }} <span class="faint">· {{ perm.plugin }}</span></span>
          </label>
        </template>
      </div>
      <div v-if="error" class="error-text" role="alert">{{ error }}</div>
    </form>
    <template #footer>
      <button class="btn" type="button" @click="editing = null">{{ t('common.cancel') }}</button>
      <button class="btn btn-primary" type="submit" form="user-form" :disabled="busy">{{ isNew ? t('common.create') : t('common.save') }}</button>
    </template>
  </Modal>
  <ConfirmDialog
    v-if="confirming && editing"
    :title="confirming === 'reset2fa' ? t('users.resetTwoFactor') : t('users.signOutEverywhere')"
    :message="confirming === 'reset2fa' ? t('users.confirmResetTwoFactor', { name: editing.username }) : t('users.confirmSignOut', { name: editing.username })"
    :confirm-text="confirming === 'reset2fa' ? t('users.resetTwoFactor') : t('users.signOutEverywhere')"
    danger
    :action="confirming === 'reset2fa' ? resetTwoFactor : signOutEverywhere"
    @close="confirming = null"
  />
</template>
