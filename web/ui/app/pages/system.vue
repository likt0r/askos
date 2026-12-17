<script setup lang="ts">
// System (#16, #17, #18) in tabs: the Host's readings, Images and Builds, the GitHub App,
// services. Host reboot and the Host's warnings stay above the tabs, in every one. The open tab is `?tab=`
// (useTabQuery). The Images tab stays mounted once opened (a running Build's live log); the
// others mount while open, the GitHub App's so that it is read again whenever it opens
// (ADR 0026). The Services tab is
// marked while a unit failed, by the same count as its badge, and the Images tab while the newest
// Build of an Image failed or was rejected.
import type { PageTab } from '~/components/PageTabs.vue'

definePageMeta({ titleKey: 'nav.system' })

const { t } = useI18n()
const system = useSystem()
const tab = useTabQuery(['host', 'images', 'github', 'services'])
const visited = useVisited(tab)

const failed = computed(() => failedUnits(system.services.value))
// an Image whose newest Build failed or was rejected: read here too (an extra, the Images tab
// shows a failed read), so that the tab says so while another is open
const images = useResource('images', { extra: true })
const badBuild = computed(() => (images.data.value?.images ?? []).some(i => i.builds?.[0] && buildBad(i.builds[0])))
const tabs = computed<PageTab[]>(() => [
  { key: 'host', label: t('system.host.title'), icon: 'i-lucide-activity' },
  { key: 'images', label: t('system.images.title'), icon: 'i-lucide-package', ...(badBuild.value ? { mark: 'error' as const, markLabel: t('system.tabs.badBuild') } : {}) },
  { key: 'github', label: t('system.tabs.github'), icon: 'i-lucide-key-round' },
  { key: 'services', label: t('system.services.title'), icon: 'i-lucide-server-cog', ...(failed.value ? { mark: 'error' as const, markLabel: t('system.services.failed', failed.value) } : {}) },
])
</script>

<template>
  <div class="mx-auto flex w-full max-w-6xl flex-col gap-4" data-testid="system-page">
    <SystemHostReboot />
    <SystemWarnings />

    <PageTabs v-model="tab" :items="tabs" :label="t('system.tabs.label')" />

    <section v-if="tab === 'host'" role="tabpanel" aria-labelledby="tab-host" data-testid="system-host">
      <HostTiles />
    </section>

    <div v-if="visited.has('images')" v-show="tab === 'images'" role="tabpanel" aria-labelledby="tab-images">
      <SystemImages />
    </div>

    <div v-if="tab === 'github'" role="tabpanel" aria-labelledby="tab-github">
      <SystemGithubAppSection />
    </div>

    <div v-if="tab === 'services'" role="tabpanel" aria-labelledby="tab-services">
      <SystemServices />
    </div>
  </div>
</template>
