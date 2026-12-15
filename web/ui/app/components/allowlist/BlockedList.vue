<script setup lang="ts">
// What a VM tried to reach in the last 24 hours and was refused, newest first, with the
// Signals of its last Alert; "Allow…" adds an Allowlist entry for a chosen time, "Forbid…" a
// Forbid for the VM (refused at once from then on, no hold), except on a row that names the VM's
// own address (a connection with no destination). Of an entry and a Forbid the more specific wins
// (ADR 0024): marks destinations an active entry allows by now, those a Forbid wins for, and those
// the proxy holds for an entry (#39), which appear the moment it holds them.
// A link with `?allow=<domain>` (a click on a `held` notification) opens the Allow dialog of that
// row, as a click on its "Allow…" would, once the list (a read that started after the link came,
// also on a page already open: only the fresh read decides) and the VM's entries and Forbids are
// read: the domain only picks a row, so a link can offer nothing the list does not, and the owner
// still chooses the duration and confirms.
// A domain not in the list, without "Allow…" there (allowed by now, or the VM's own address), or
// not in the form of one, or a list that cannot be read, opens nothing and says so. The query is
// dropped once handled.
import type { AllowlistEntry, BlockedDestination, ForbidEntry } from '~/utils/access'

const props = withDefaults(defineProps<{
  vm: string
  entries: AllowlistEntry[]
  forbids?: ForbidEntry[]
  /** whether the entries and Forbids are read (or failed to be): what "Allow…" depends on */
  listsRead?: boolean
}>(), { forbids: () => [], listsRead: true })
const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const toast = useToast()
const tr = useTranslator()
const when = useWhen()
const now = useNow(1000)

// the resource `blocked`: read again on this VM's `alert` and `held` events, at most once a second
const blocked = useResource('blocked', { params: () => ({ vm: props.vm }) })
const rows = computed<BlockedDestination[]>(() => (Array.isArray(blocked.data.value) ? blocked.data.value : []))
const loaded = computed(() => blocked.data.value !== undefined)
const allowing = ref<string | null>(null)
const allowOpen = computed({
  get: () => allowing.value !== null,
  set: (v: boolean) => { if (!v) allowing.value = null },
})
const forbidding = ref<string | null>(null)
const forbidOpen = computed({
  get: () => forbidding.value !== null,
  set: (v: boolean) => { if (!v) forbidding.value = null },
})

// why it was blocked in the UI language (#69); the proxy's English reason on hover
function reason(r: BlockedDestination) {
  return blockedReason(r, tr)
}

// the more specific of an entry and a Forbid wins (ADR 0024)
function forbiddenNow(domain: string) {
  return !!forbidWins(domain, props.entries, props.forbids, now.value)
}

function allowedBy(domain: string) {
  return !forbiddenNow(domain) && coveredBy(domain, props.entries, now.value)
}

// the row a link asks to allow (ALLOW_QUERY): what its "Allow…" button would open, else nothing
const asked = computed(() => route.query[ALLOW_QUERY])
// it decides on a read of the list that started after the link came: the page opening reads the
// list (a `fresh` resource), and a link that comes to the open page (a notification's click only
// changes the query) asks for a read of its own, which keeps to the list's spacing (a `held` event
// a moment before may have marked it stale already: that read is the one waited for)
const askedKey = (value: unknown) => (value === undefined ? undefined : JSON.stringify(value))
let came = askedKey(asked.value)
const readSince = ref(true)
watch([asked, loaded, () => blocked.fetching.value, () => props.listsRead, () => blocked.error.value, readSince], () => {
  const value = asked.value
  const key = askedKey(value)
  if (key !== came) {
    came = key
    if (key !== undefined) {
      readSince.value = false
      void blocked.readAfter().then(() => {
        if (came === key) readSince.value = true
      })
    }
  }
  if (value === undefined || !readSince.value) return
  // the list as it is now: a destination held a moment ago may be missing from one read before.
  // A read on the way is waited for also while an earlier one's failure still shows (it stays
  // while the cache holds data): only the fresh read decides
  if (blocked.fetching.value) return
  if (!blocked.error.value && (!loaded.value || !props.listsRead)) return
  const domain = allowTarget(Array.isArray(value) ? value[0] : value)
  const shown = domain && !blocked.error.value ? rows.value.filter(r => r.domain === domain) : []
  const row = shown.find(allowable)
  if (row && !allowedBy(row.domain)) {
    forbidding.value = null
    allowing.value = row.domain
  }
  else {
    const why = !domain ? 'invalid' : blocked.error.value ? 'unread' : row ? 'allowedNow' : shown.length ? 'noAllow' : 'notBlocked'
    toast.add({ color: 'warning', icon: 'i-lucide-info', title: t(`webTab.blocked.asked.${why}`, { domain: domain ?? '' }) })
  }
  const { [ALLOW_QUERY]: _, ...rest } = route.query
  void router.replace({ query: rest })
}, { immediate: true })

</script>

<template>
  <section class="space-y-2" data-testid="blocked">
    <div class="flex items-center gap-2">
      <h3 class="font-medium text-highlighted">
        {{ t('webTab.blocked.title') }}
      </h3>
      <span v-if="loaded" class="text-sm text-muted">{{ t('webTab.blocked.count', rows.length) }}</span>
      <span class="flex-1" />
      <UButton color="neutral" variant="ghost" size="sm" icon="i-lucide-refresh-cw" :loading="blocked.fetching.value" :aria-label="t('access.common.refresh')" @click="blocked.retry()" />
    </div>
    <ReadFailure :resource="blocked" data-testid="blocked-error" />
    <p v-if="!loaded && !blocked.error.value" class="text-sm text-muted">
      {{ t('access.common.loading') }}
    </p>
    <p v-else-if="loaded && !rows.length" class="text-sm text-muted" data-testid="blocked-empty">
      {{ t('webTab.blocked.empty') }}
    </p>
    <ul v-else-if="rows.length" class="divide-y divide-default rounded-lg border border-default bg-default">
      <li
        v-for="r in rows"
        :key="(allowable(r) ? 'to ' : 'from ') + r.domain"
        class="flex flex-col gap-1.5 px-4 py-2.5 sm:flex-row sm:items-center sm:gap-4"
        data-testid="blocked-row"
        :data-domain="r.domain"
      >
        <div class="min-w-0 flex-1 space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <span class="break-all font-mono text-sm text-highlighted">{{ r.domain }}</span>
            <WatchlistSignalBadges v-if="r.suspicious.length" :names="r.suspicious" />
            <UBadge v-if="allowedBy(r.domain)" color="success" variant="soft" size="sm" icon="i-lucide-check" :label="t('webTab.blocked.allowedNow')" data-testid="blocked-allowed" />
            <UBadge v-else-if="forbiddenNow(r.domain)" color="error" variant="soft" size="sm" icon="i-lucide-ban" :label="t('webTab.blocked.forbiddenNow')" data-testid="blocked-forbidden" />
            <UBadge v-else-if="heldFor(r, now)" color="warning" variant="soft" size="sm" icon="i-lucide-hourglass" :label="t('webTab.blocked.held', { seconds: heldFor(r, now) })" :title="t('webTab.blocked.heldHint')" data-testid="blocked-held" />
          </div>
          <p class="text-xs text-muted">
            <template v-if="r.count">
              {{ t('webTab.blocked.times', r.count) }} ·
            </template>
            {{ t('webTab.blocked.last', { when: when.ago(r.last, now) }) }} · <span data-testid="blocked-reason" :title="reason(r) !== r.reason ? r.reason : undefined">{{ reason(r) }}</span>
          </p>
        </div>
        <div v-if="allowable(r)" class="flex shrink-0 flex-wrap gap-2 self-start sm:self-center">
          <UButton
            v-if="!allowedBy(r.domain)"
            color="neutral"
            variant="outline"
            size="sm"
            icon="i-lucide-plus"
            :label="t('webTab.blocked.allow')"
            data-testid="blocked-allow"
            @click="allowing = r.domain"
          />
          <UButton
            v-if="!forbiddenNow(r.domain)"
            color="error"
            variant="outline"
            size="sm"
            icon="i-lucide-ban"
            :label="t('webTab.blocked.forbid')"
            data-testid="blocked-forbid"
            @click="forbidding = r.domain"
          />
        </div>
      </li>
    </ul>

    <AllowlistAddDialog
      v-model:open="allowOpen"
      :domain="allowing ?? ''"
      :scope="props.vm"
      :vms="[props.vm]"
    />
    <AllowlistForbidDialog
      v-model:open="forbidOpen"
      :domain="forbidding ?? ''"
      :vm="props.vm"
    />
  </section>
</template>
