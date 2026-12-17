<script setup lang="ts">
// A VM's detail: in the top bar its state, Image and lifecycle actions (#13); above the tabs
// the Alert that paused it (#11) and what does not answer when it does not respond (#54), in
// every tab; then the tabs Overview, Web, Access (#3), Configuration, Log, Pair (#19), each a
// nested page.
import type { PageTab } from '~/components/PageTabs.vue'

const { t } = useI18n()
const route = useRoute()
const { vms, loaded } = useVms()

const name = computed(() => String(route.params.vm))
const vm = computed(() => vms.value.find(v => v.name === name.value))
// what the owner must not overlook says so on its tab: Open web (the Web tab is no longer the
// first) and a Workflow grant
const now = useNow(10000)
const active = (until: string | null | undefined) => {
  const ms = until ? Date.parse(until) : NaN
  return Number.isFinite(ms) && ms > now.value
}
const webOpen = computed(() => active(vm.value?.open_web_until))
const granted = computed(() => active(vm.value?.workflow_grant?.until))
const tabs = computed<PageTab[]>(() => [
  { key: 'overview', label: t('tabs.overview'), icon: 'i-lucide-layout-dashboard', to: `/vms/${name.value}/overview` },
  { key: 'web', label: t('tabs.web'), icon: 'i-lucide-globe', to: `/vms/${name.value}/web`, ...(webOpen.value ? { mark: 'warning' as const, markLabel: t('tabs.marks.openWeb') } : {}) },
  { key: 'access', label: t('tabs.access'), icon: 'i-lucide-key-round', to: `/vms/${name.value}/access`, ...(granted.value ? { mark: 'warning' as const, markLabel: t('tabs.marks.workflowGrant') } : {}) },
  { key: 'config', label: t('tabs.config'), icon: 'i-lucide-sliders-horizontal', to: `/vms/${name.value}/config` },
  { key: 'log', label: t('tabs.log'), icon: 'i-lucide-scroll-text', to: `/vms/${name.value}/log` },
  { key: 'pair', label: t('tabs.pair'), icon: 'i-lucide-smartphone', to: `/vms/${name.value}/pair` },
])
</script>

<template>
  <div class="space-y-4">
    <p v-if="!loaded" class="text-sm text-muted">
      {{ t('vms.loading') }}
    </p>
    <UAlert
      v-else-if="!vm"
      color="neutral"
      variant="subtle"
      icon="i-lucide-search-x"
      :title="t('vms.notFound', { name })"
      data-testid="vm-not-found"
    />
    <template v-else>
      <PageBar>
        <template #info>
          <!-- the name is cut long before the state (the shell's shrink factors); the Image shows where there is room -->
          <VmStateBadge :state="vm.state" :by-alert="!!pausedByAlert(vm)" class="min-w-0" />
          <span v-if="vm.image" class="hidden truncate font-mono text-xs text-muted xl:inline" data-testid="vm-image">{{ vm.image }}<template v-if="vm.build_pin"> @ {{ vm.build_pin }}</template></span>
        </template>
        <template #actions>
          <VmActions :vm="vm" />
        </template>
      </PageBar>
      <div class="space-y-4" data-testid="vm-detail">
        <VmPausedByAlert :vm="vm" />
        <VmNotResponding :vm="vm" />
        <PageTabs :items="tabs" :label="t('tabs.label')" />
        <NuxtPage />
      </div>
    </template>
  </div>
</template>
