<script setup lang="ts">
// The app shell: navigation, the top bar (where the visitor is, and what the page puts there:
// components/PageBar), the live connection's state, the page (or the fault that stopped it)
// and the host bar at the foot.
import type { NavigationMenuItem } from '@nuxt/ui'

const { t } = useI18n()
const route = useRoute()
const live = useLive()
const release = useRelease()
useNotificationListener()       // browser notifications for `notification` events (#21)

const items = computed<NavigationMenuItem[]>(() => [
  { label: t('nav.vms'), 'data-testid': 'nav-vms', icon: 'i-lucide-server', to: '/vms' },
  { label: t('nav.allowlist'), 'data-testid': 'nav-allowlist', icon: 'i-lucide-list-checks', to: '/allowlist' },
  { label: t('nav.watchlist'), 'data-testid': 'nav-watchlist', icon: 'i-lucide-radar', to: '/watchlist' },
  { label: t('nav.activity'), 'data-testid': 'nav-activity', icon: 'i-lucide-history', to: '/activity' },
  { label: t('nav.system'), 'data-testid': 'nav-system', icon: 'i-lucide-cpu', to: '/system' },
  { label: t('nav.settings'), 'data-testid': 'nav-settings', icon: 'i-lucide-settings', to: '/settings' },
])

// a VM's pages: the top bar leads back to the list
const vm = computed(() => (typeof route.params.vm === 'string' ? route.params.vm : null))
const title = computed(() => {
  if (vm.value) return vm.value
  const key = route.meta.titleKey
  return typeof key === 'string' ? t(key) : t('app.title')
})
provide(PAGE_BAR, true)

function online() {
  live.reconnectNow()
}

onMounted(() => {
  live.start()
  window.addEventListener('online', online)
})
onBeforeUnmount(() => {
  window.removeEventListener('online', online)
})
</script>

<template>
  <UDashboardGroup storage="local" storage-key="agentbox-dashboard" unit="rem">
    <UDashboardSidebar
      collapsible
      :default-size="15"
      :min-size="12"
      :max-size="20"
      :collapsed-size="4"
      :ui="{ footer: 'flex-col items-stretch gap-1 lg:border-t lg:border-default' }"
    >
      <template #header="{ collapsed }">
        <!-- collapsed it is its icon alone: the tooltip and the name say what it is -->
        <UTooltip :text="t('app.host')" :disabled="!collapsed" :content="{ side: 'right' }">
          <NuxtLink to="/vms" class="flex items-center gap-2 font-semibold text-highlighted min-w-0" :aria-label="t('app.host')">
            <UIcon name="i-lucide-box" class="size-5 shrink-0 text-primary" />
            <span v-if="!collapsed" class="truncate">{{ t('app.host') }}</span>
          </NuxtLink>
        </UTooltip>
      </template>

      <template #default="{ collapsed }">
        <UNavigationMenu
          :items="items"
          orientation="vertical"
          :collapsed="collapsed"
          tooltip
          :aria-label="t('nav.label')"
        />
      </template>

      <template #footer="{ collapsed }">
        <ConnectionStatus :collapsed="collapsed" />
        <LanguageSwitch :collapsed="collapsed" />
        <SignOutButton :collapsed="collapsed" />
        <p v-if="release && !collapsed" class="px-2 text-xs tabular-nums text-dimmed" data-testid="release">
          Agent Box v{{ release }}
        </p>
      </template>
    </UDashboardSidebar>

    <div class="flex min-w-0 flex-1 flex-col h-svh">
      <!-- one row that must not wrap: a page's title stays whole and its facts are cut first; a VM's
           name gives way long before its state does (the shrink factors) -->
      <UDashboardNavbar :title="title" :ui="{ title: vm ? 'min-w-14 shrink-[999] sm:min-w-24' : 'shrink-0' }">
        <!-- below lg the sidebar is a drawer, opened by this button -->
        <template #toggle>
          <UTooltip :text="t('nav.openMenu')">
            <UDashboardSidebarToggle :aria-label="t('nav.openMenu')" />
          </UTooltip>
        </template>
        <template #leading>
          <UTooltip :text="t('nav.toggleSidebar')">
            <UDashboardSidebarCollapse class="max-lg:hidden" />
          </UTooltip>
        </template>
        <template v-if="vm" #title>
          <span class="flex min-w-0 items-center gap-1.5" data-testid="vm-crumb">
            <UTooltip :text="t('vms.back')">
              <NuxtLink to="/vms" class="flex shrink-0 items-center font-normal text-muted hover:text-highlighted" :aria-label="t('vms.back')" data-testid="vms-back">
                <!-- a phone has no room for the word: an arrow back -->
                <UIcon name="i-lucide-arrow-left" class="size-5 sm:hidden" />
                <span class="max-sm:hidden">{{ t('nav.vms') }}</span>
              </NuxtLink>
            </UTooltip>
            <UIcon name="i-lucide-chevron-right" class="size-4 shrink-0 text-dimmed max-sm:hidden" aria-hidden="true" />
            <span class="min-w-[3ch] truncate">{{ vm }}</span>
          </span>
        </template>
        <template #trailing>
          <div :id="PAGE_BAR_INFO" class="flex min-w-0 items-center gap-2 overflow-hidden ps-1 text-sm" data-testid="page-bar-info" />
        </template>
        <template #right>
          <div :id="PAGE_BAR_ACTIONS" class="flex min-w-0 items-center gap-1.5" data-testid="page-bar-actions" />
          <ConnectionStatus compact class="lg:hidden" />
        </template>
      </UDashboardNavbar>
      <NotificationsReloadPrompt />
      <ConnectionNotice />
      <main class="min-h-0 flex-1 overflow-y-auto p-4 sm:p-6">
        <FaultBoundary>
          <slot />
        </FaultBoundary>
      </main>
      <HostBar />
    </div>
  </UDashboardGroup>
</template>
