<script setup lang="ts">
// All settings in tabs, one per group, and this browser's notifications as the last tab. The
// draft lives in useSettings, not in a tab, so it survives switching tabs, and one Save (in the
// top bar) sends the changed ones of every tab together (all or nothing). A tab with an unsaved
// change or a field with a problem is marked, so nothing is forgotten in a tab that is not open.
// The notices stay above the tabs, in every one.
import type { PageTab } from '~/components/PageTabs.vue'

const { t, te } = useI18n()
const s = useSettings()
const { info, draft, errors, keys, dirty, loading, saving, saveError, saved, changedElsewhere } = s
const { chosen, followDefaultLanguage } = useLanguage()

// a new default language applies in this browser as soon as PATCH answers, before the form
// reloads (unless a language was chosen here)
watch(saved, (answer) => {
  const language = answer?.changed?.default_language
  if (language) void followDefaultLanguage(language.to)
})

// icons are written out so that the icon bundle, built by scanning the source, has them
const GROUP_ICONS: Record<string, string> = {
  schedule: 'i-lucide-calendar-clock',
  newVms: 'i-lucide-square-plus',
  access: 'i-lucide-shield-check',
  controlRoom: 'i-lucide-monitor',
  other: 'i-lucide-list',
}

// settings of a key this UI does not know yet (a newer backend) still show, at the end
const extra = computed(() => keys.value.filter(k => !(k in SETTING_SPECS)))
const groups = computed(() => [
  ...SETTING_GROUPS.map(g => ({ ...g, keys: g.keys.filter(k => k in info.value) })).filter(g => g.keys.length),
  ...(extra.value.length ? [{ id: 'other', keys: extra.value }] : []),
])

const changedKeys = computed(() => saved.value ? Object.keys(saved.value.changed ?? {}) : [])
const laterKeys = computed(() => changedKeys.value.filter(k => saved.value?.applies_later && k in saved.value.applies_later
  && !(k === 'default_language' && !chosen.value)))      // it applied here already
const problems = computed(() => Object.keys(errors).length)

const tabs = computed<PageTab[]>(() => [
  ...groups.value.map((g) => {
    const mark = g.keys.some(k => k in errors) ? 'error' as const : g.keys.some(k => dirty.value.includes(k)) ? 'warning' as const : null
    return {
      key: g.id,
      label: t(`settings.groups.${g.id}`),
      icon: GROUP_ICONS[g.id] ?? 'i-lucide-list',
      ...(mark ? { mark, markLabel: t(mark === 'error' ? 'settings.marks.error' : 'settings.marks.changed') } : {}),
    }
  }),
  { key: 'notifications', label: t('notifications.tab'), icon: 'i-lucide-bell' },
])
const tab = useTabQuery(() => tabs.value.map(x => x.key))

function label(key: string) {
  const path = `settings.fields.${key}.label`
  return te(path) ? t(path) : key
}
</script>

<template>
  <div class="flex flex-col gap-4" data-testid="settings-form">
    <PageBar>
      <template v-if="dirty.length || saving" #actions>
        <!-- on a phone both are their icons (the tooltips name them): the bar is one row. Discard
             stands apart from Save there, so that a thumb does not drop the draft by mistake -->
        <UTooltip :text="t('settings.discard')">
          <UButton
            :label="t('settings.discard')"
            :aria-label="t('settings.discard')"
            icon="i-lucide-undo-2"
            color="neutral"
            variant="ghost"
            :disabled="saving"
            :ui="{ label: 'max-sm:hidden' }"
            class="shrink-0 max-sm:me-3"
            data-testid="settings-discard"
            @click="s.discard()"
          />
        </UTooltip>
        <UTooltip :text="t('settings.save', dirty.length)">
          <UButton :label="t('settings.save', dirty.length)" :aria-label="t('settings.save', dirty.length)" :loading="saving" icon="i-lucide-save" :ui="{ label: 'max-sm:hidden' }" class="shrink-0" data-testid="settings-save" @click="s.save()" />
        </UTooltip>
      </template>
    </PageBar>

    <p v-if="loading && !keys.length" class="text-sm text-muted" data-testid="settings-loading">
      {{ t('settings.loading') }}
    </p>
    <ReadFailure :resource="s.settings" data-testid="settings-load-error" />

    <UAlert
      v-if="changedElsewhere"
      color="info"
      variant="subtle"
      icon="i-lucide-info"
      :title="t('settings.changedElsewhere')"
      data-testid="settings-changed-elsewhere"
    />
    <UAlert
      v-if="saved"
      color="success"
      variant="subtle"
      icon="i-lucide-check"
      :title="changedKeys.length ? t('settings.saved', changedKeys.length) : t('settings.unchanged')"
      data-testid="settings-saved"
    >
      <template v-if="changedKeys.length" #description>
        <ul class="list-disc ps-4">
          <li v-for="k in changedKeys" :key="k">
            {{ label(k) }}<span v-if="laterKeys.includes(k)"> — {{ t('settings.savedLater') }}</span>
          </li>
        </ul>
      </template>
    </UAlert>
    <ChangeFailure :error="saveError" data-testid="settings-save-error" />
    <UAlert
      v-if="problems"
      color="error"
      variant="subtle"
      icon="i-lucide-circle-alert"
      :title="t('settings.problems', { n: problems })"
      data-testid="settings-problems"
    />

    <!-- not before the Settings are read (or the read failed): until then the only tab would be
         Notifications, also for an address that names another -->
    <template v-if="keys.length || !loading">
      <PageTabs v-model="tab" :items="tabs" :label="t('settings.tabs.label')" />

      <template v-for="g in groups" :key="g.id">
        <section v-if="tab === g.id" role="tabpanel" :aria-labelledby="`tab-${g.id}`" class="rounded-lg border border-default bg-default" :data-group="g.id">
          <div class="divide-y divide-default px-4">
            <SettingsField
              v-for="k in g.keys"
              :key="k"
              :name="k"
              :info="info[k]!"
              :model-value="draft[k] ?? ''"
              :error="errors[k]"
              @update:model-value="s.setDraft(k, $event)"
              @restore="s.restoreDefault(k)"
            />
          </div>
        </section>
      </template>

      <div v-if="tab === 'notifications'" role="tabpanel" aria-labelledby="tab-notifications">
        <NotificationsPreferences />
      </div>

      <p v-else class="flex items-start gap-2 text-sm text-muted" data-testid="settings-host-only">
        <UIcon name="i-lucide-lock" class="mt-0.5 size-4 shrink-0" />
        <span>{{ t('settings.hostOnly') }}</span>
      </p>
    </template>
  </div>
</template>
