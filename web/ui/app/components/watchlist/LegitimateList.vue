<script setup lang="ts">
// The Legitimate domains: the Host's (add, change the note, remove after asking) and the
// built-in ones (read-only). A domain that would lift strong Signals can only be added on
// the Host with --force (ADR 0009); the refusal shows the command. A pattern (a Regex entry,
// ADR 0013), marked and shown verbatim, lifts only weak Signals, so it needs no --force.
import type { LegitimateDomain, RegexCheck, Target } from '~/utils/access'
import { addedByHand } from '~/utils/access'

// the resource `legitimate`
const list = useResource('legitimate')
const domains = computed<LegitimateDomain[]>(() => (Array.isArray(list.data.value) ? list.data.value : []))
const loaded = computed(() => list.data.value !== undefined)
const { t } = useI18n()
const errorText = useErrorText()
const toast = useToast()
const when = useWhen()

const filter = ref('')
const showAll = ref(false)
// the Host's first, then the built-in ones
const rows = computed(() => {
  const q = filter.value.trim().toLowerCase()
  const all = [...domains.value].sort((a, b) => Number(a.builtin) - Number(b.builtin) || entryValue(a).localeCompare(entryValue(b)))
  return q ? all.filter(d => entryValue(d).toLowerCase().includes(q) || d.note.toLowerCase().includes(q)) : all
})
const visible = computed(() => (showAll.value || filter.value ? rows.value : rows.value.slice(0, 12)))

// adding
const kind = ref<'domain' | 'regex'>('domain')
const domainInput = ref('')
const patternInput = ref('')
const checked = ref<RegexCheck | null>(null)
const note = ref('')
// a domain that would lift strong Signals only the CLI may add (--force): the view says so with
// the command
const addChange = useChange('legitimateAdd', { form: true, own: ['force_required'] })
const adding = addChange.busy
// the domain whose refusal shows the command for the Host; a pattern's shows no command
const refused = ref<string | null>(null)
const forced = computed(() => addChange.error.value instanceof ApiError && addChange.error.value.code === 'force_required')
const domain = computed(() => normalizeDomain(domainInput.value))
const pattern = computed(() => patternInput.value.trim())
const canAdd = computed(() => (kind.value === 'regex' ? looksLikePattern(pattern.value) : looksLikeDomain(domain.value))
  && note.value.length <= 200)

async function add() {
  if (!canAdd.value) return
  refused.value = null
  const entry: Target = kind.value === 'regex' ? { domain: null, regex: pattern.value } : { domain: domain.value, regex: null }
  // listed before: the list may be read again (its Activity entry) before the answer is handled
  const listed = domains.value.some(x => entryValue(x) === entryValue(entry) && (x.regex != null) === (entry.regex != null))
  const r = await addChange.run({ target: entry, note: note.value.trim() })
  if (!r.ok) {
    if (r.error instanceof ApiError && r.error.code === 'force_required') refused.value = entry.domain
    return
  }
  const answer = r.data as { builtin?: boolean } | null
  const fresh = !answer?.builtin && !listed
  toast.add({ color: 'success', icon: 'i-lucide-circle-check', title: t(fresh ? 'watchlist.legitimate.added' : 'watchlist.legitimate.already', { domain: entryValue(entry) }) })
  domainInput.value = ''
  patternInput.value = ''
  note.value = ''
}

// note and removal
type Dialog = 'note' | 'remove'
const dialog = ref<Dialog | null>(null)
const target = ref<LegitimateDomain | null>(null)
const noteChange = useChange('setLegitimateNote', { form: true })
const removeChange = useChange('legitimateRemove', { form: true })
const busy = computed(() => noteChange.busy.value || removeChange.busy.value)
const failure = computed(() => noteChange.shown.value ?? removeChange.shown.value)
const noteText = ref('')
const dialogOpen = (d: Dialog) => computed({
  get: () => dialog.value === d,
  set: (v: boolean) => { if (!v && !busy.value) dialog.value = null },
})
const noteOpen = dialogOpen('note')
const removeOpen = dialogOpen('remove')

function openDialog(d: Dialog, e: LegitimateDomain) {
  target.value = e
  noteChange.reset()
  removeChange.reset()
  noteText.value = e.note
  dialog.value = d
}

async function done(result: Promise<{ ok: boolean }>, text: string) {
  if (!(await result).ok) return
  toast.add({ color: 'success', icon: 'i-lucide-circle-check', title: text })
  dialog.value = null
}

const targetValue = computed(() => (target.value ? entryValue(target.value) : ''))

function saveNote() {
  const e = target.value!
  void done(noteChange.run({ target: e, note: noteText.value.trim() }),
    t('watchlist.legitimate.noteSaved', { domain: entryValue(e) }))
}

function remove() {
  const e = target.value!
  void done(removeChange.run(e), t('watchlist.legitimate.removed', { domain: entryValue(e) }))
}
</script>

<template>
  <section class="space-y-3" data-testid="legitimate">
    <div class="flex flex-wrap items-center gap-2">
      <h3 class="font-medium text-highlighted">
        {{ t('watchlist.legitimate.title') }}
      </h3>
      <span v-if="loaded" class="text-sm text-muted">{{ t('watchlist.legitimate.count', domains.length) }}</span>
      <span class="flex-1" />
      <UInput v-model="filter" size="sm" icon="i-lucide-search" :placeholder="t('watchlist.legitimate.filter')" :aria-label="t('watchlist.legitimate.filter')" class="w-full sm:w-56" />
    </div>
    <p class="text-sm text-muted">
      {{ t('watchlist.legitimate.intro') }}
    </p>

    <form class="grid gap-2 rounded-lg border border-default p-3 sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)_auto]" novalidate data-testid="legitimate-add" @submit.prevent="add">
      <AccessEntryKind v-model="kind" size="xs" class="sm:col-span-3" />
      <UInput v-if="kind === 'domain'" v-model="domainInput" placeholder="registry.example" autocomplete="off" spellcheck="false" class="font-mono" :aria-label="t('watchlist.legitimate.domain')" data-testid="legitimate-add-domain" />
      <UInput v-else v-model="patternInput" placeholder="^mirror[0-9]+\.vendor\.example$" autocomplete="off" spellcheck="false" class="font-mono" :aria-label="t('regex.pattern')" data-testid="legitimate-add-regex" />
      <UInput v-model="note" :placeholder="`${t('watchlist.legitimate.note')} (${t('watchlist.legitimate.optional')})`" :aria-label="t('watchlist.legitimate.note')" data-testid="legitimate-add-note" />
      <UButton type="submit" icon="i-lucide-plus" :label="t('watchlist.legitimate.add')" :loading="adding" :disabled="!canAdd" data-testid="legitimate-add-submit" />
      <template v-if="kind === 'regex'">
        <p class="text-xs text-muted sm:col-span-3">
          {{ t('watchlist.legitimate.regexWeakOnly') }}
        </p>
        <AccessRegexCheck v-model:checked="checked" list="legitimate" :pattern="patternInput" class="sm:col-span-3" />
      </template>
    </form>
    <p v-if="note.length > 200" class="text-sm text-error">
      {{ t('watchlist.legitimate.tooLong') }}
    </p>
    <ChangeFailure :error="addChange.shown.value" data-testid="legitimate-add-error" />
    <UAlert v-if="forced" color="error" variant="subtle" icon="i-lucide-circle-alert" :title="errorText(addChange.error.value)" role="alert" data-testid="legitimate-add-error">
      <template v-if="refused" #description>
        {{ t('watchlist.legitimate.onlyCli') }}
        <code class="mt-1 block break-all font-mono text-xs">sudo agentbox legitimate-add {{ refused }} --force</code>
      </template>
    </UAlert>
    <ReadFailure :resource="list" data-testid="legitimate-read-error" />

    <ul v-if="visible.length" class="divide-y divide-default rounded-lg border border-default bg-default" data-testid="legitimate-list">
      <li v-for="d in visible" :key="d.regex != null ? `regex:${d.regex}` : d.domain!" class="flex flex-col gap-1 px-4 py-2 sm:flex-row sm:items-start sm:gap-3" data-testid="legitimate-row" :data-domain="d.domain ?? undefined" :data-regex="d.regex ?? undefined" :data-builtin="d.builtin">
        <span class="flex flex-wrap items-center gap-1 sm:w-56 sm:shrink-0">
          <UTooltip v-if="d.regex != null" :text="t('watchlist.legitimate.regexHint')">
            <UBadge color="warning" variant="outline" size="sm" icon="i-lucide-regex" :label="t('regex.badge')" data-testid="entry-regex" />
          </UTooltip>
          <UTooltip v-if="d.refused" :text="d.refused">
            <UBadge color="error" variant="subtle" size="sm" icon="i-lucide-ban" :label="t('regex.refused')" data-testid="entry-refused" />
          </UTooltip>
          <span class="break-all font-mono text-sm text-highlighted">{{ entryValue(d) }}</span>
        </span>
        <div class="min-w-0 flex-1 space-y-0.5 text-xs">
          <UTooltip v-if="d.builtin" :text="t('watchlist.legitimate.builtinHint')">
            <UBadge color="neutral" variant="outline" size="sm" :label="t('watchlist.legitimate.builtin')" />
          </UTooltip>
          <p v-if="d.note" class="text-sm text-default" data-testid="legitimate-note">
            {{ d.note }}
          </p>
          <p v-if="!d.builtin && addedByHand(d.added_by) && d.added" class="text-dimmed">
            {{ t('watchlist.legitimate.addedBy', { who: d.added_by, when: when.at(d.added) }) }}
          </p>
        </div>
        <span v-if="!d.builtin" class="flex shrink-0 gap-1">
          <UTooltip :text="t('watchlist.legitimate.editNote')">
            <UButton color="neutral" variant="ghost" size="sm" icon="i-lucide-pencil" :aria-label="t('watchlist.legitimate.editNote')" data-testid="legitimate-note-edit" @click="openDialog('note', d)" />
          </UTooltip>
          <UButton
            color="error"
            variant="ghost"
            size="sm"
            icon="i-lucide-trash-2"
            :aria-label="t('watchlist.legitimate.removeOne', { domain: entryValue(d) })"
            data-testid="legitimate-remove"
            @click="openDialog('remove', d)"
          />
        </span>
      </li>
    </ul>
    <p v-else-if="loaded" class="text-sm text-muted">
      {{ t('watchlist.legitimate.none') }}
    </p>
    <UButton
      v-if="!filter && rows.length > 12"
      color="neutral"
      variant="link"
      size="sm"
      :label="showAll ? t('watchlist.legitimate.fewer') : t('watchlist.legitimate.all', rows.length)"
      @click="showAll = !showAll"
    />

    <UModal v-model:open="noteOpen" :title="t('watchlist.legitimate.noteTitle', { domain: targetValue })">
      <template #body>
        <form class="space-y-3" @submit.prevent="saveNote">
          <UInput v-model="noteText" class="w-full" autofocus data-testid="legitimate-note-input" />
          <p v-if="noteText.length > 200" class="text-sm text-error">
            {{ t('watchlist.legitimate.tooLong') }}
          </p>
          <ChangeFailure :error="failure" />
        </form>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton color="neutral" variant="outline" :label="t('access.common.cancel')" :disabled="busy" @click="noteOpen = false" />
          <UButton icon="i-lucide-save" :label="t('access.common.save')" :loading="busy" :disabled="noteText.length > 200" data-testid="legitimate-note-save" @click="saveNote" />
        </div>
      </template>
    </UModal>

    <AccessConfirmDialog
      v-model:open="removeOpen"
      :title="t('watchlist.legitimate.removeTitle', { domain: targetValue })"
      :description="t('watchlist.legitimate.removeText')"
      :confirm-label="t('watchlist.legitimate.remove')"
      :busy="busy"
      :failure="failure"
      @confirm="remove"
    />
  </section>
</template>
