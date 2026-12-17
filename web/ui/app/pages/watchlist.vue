<script setup lang="ts">
// The Watchlist view in tabs: the Alerts across VMs (mark as seen) with the Harmless marks, the
// domain check, the hand-maintained Watchlist and the Legitimate domains, and the state of
// the Feeds. Each section asks for its resources by name; the resources module reads them again
// when they change (and the domain check with them). The open tab is `?tab=` (useTabQuery).
// The Alerts tab counts the open Alerts, read from the same resource as its panel. The check
// and the Lists tabs stay mounted once opened, so that what was typed there (a domain and its
// result, an entry not yet added) survives a look at another tab; the others mount while open.
import type { PageTab } from '~/components/PageTabs.vue'

definePageMeta({ titleKey: 'nav.watchlist' })

const { t } = useI18n()
const { unseen } = useAlerts()
// the Watchlist itself, read here: a read of it that failed, and that the Host cannot read it
// (the proxy then lets nothing through), show above the tabs, whichever is open; its sections
// (HandList, Feeds) are extras. A Feed that needs a look marks its tab
const list = useResource('watchlist')
const now = useNow(60000)
const unreadable = computed(() => list.data.value?.unreadable ?? null)
const feedTrouble = computed(() => Object.values(list.data.value?.feeds ?? {}).some(f => feedProblem(f, list.data.value?.feed_interval_hours, now.value / 1000) !== null))
const tab = useTabQuery(['alerts', 'check', 'lists', 'feeds'])
const visited = useVisited(tab)

const tabs = computed<PageTab[]>(() => [
  { key: 'alerts', label: t('watchlist.alerts.title'), icon: 'i-lucide-siren', count: unseen.value.length },
  { key: 'check', label: t('watchlist.check.title'), icon: 'i-lucide-search-check' },
  { key: 'lists', label: t('watchlist.tabs.lists'), icon: 'i-lucide-list' },
  { key: 'feeds', label: t('watchlist.feeds.title'), icon: 'i-lucide-rss', ...(feedTrouble.value ? { mark: 'warning' as const, markLabel: t('watchlist.tabs.feedTrouble') } : {}) },
])

// "check" on an Alert: the check tab may never have been open, so its component may not exist
// yet; the domain waits here until it does
const checker = ref<{ check: (d?: string) => Promise<void> } | null>(null)
const pending = ref<string | null>(null)
function check(domain: string) {
  pending.value = domain
  visited.add('check')
  tab.value = 'check'
  // the button pressed goes with its tab: the focus moves to the tab that opened
  void nextTick(() => document.getElementById('tab-check')?.focus())
}
watch([checker, pending], ([c, domain]) => {
  if (!c || domain === null) return
  pending.value = null
  void c.check(domain)
}, { flush: 'post' })
</script>

<template>
  <div class="space-y-4">
    <ReadFailure :resource="list" data-testid="hand-list-error" />
    <UAlert v-if="unreadable" color="error" variant="subtle" icon="i-lucide-circle-alert" :title="t('errors.watchlist_unreadable')" :description="unreadable" role="alert" data-testid="hand-list-unreadable" />

    <PageTabs v-model="tab" :items="tabs" :label="t('watchlist.tabs.label')" />

    <div v-if="tab === 'alerts'" class="space-y-6" role="tabpanel" aria-labelledby="tab-alerts" data-testid="watchlist-alerts">
      <WatchlistAlertsPanel @check="check" />
      <WatchlistHarmlessList />
    </div>

    <div v-if="visited.has('check')" v-show="tab === 'check'" role="tabpanel" aria-labelledby="tab-check" data-testid="watchlist-check">
      <WatchlistDomainCheck ref="checker" />
    </div>

    <div v-if="visited.has('lists')" v-show="tab === 'lists'" class="space-y-8" role="tabpanel" aria-labelledby="tab-lists" data-testid="watchlist-lists">
      <WatchlistHandList />
      <WatchlistLegitimateList />
    </div>

    <div v-if="tab === 'feeds'" role="tabpanel" aria-labelledby="tab-feeds" data-testid="watchlist-feeds-panel">
      <WatchlistFeeds />
    </div>
  </div>
</template>
