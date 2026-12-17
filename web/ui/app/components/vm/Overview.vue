<script setup lang="ts">
// A VM at a glance (the Overview tab), read only: state and memory in use, agents, connected
// devices and SSH sessions, System disk (age, Build, Reset due and why an automatic Reset was
// postponed) and the rest of its record. What can be changed is in the Configuration tab
// (VmConfiguration). Everything comes live from the `vm` and `host` events.
import type { Vm } from '~/utils/live'

const props = defineProps<{ vm: Vm }>()
const { t, te, locale } = useI18n()

// devices connected to the Orca port, and SSH sessions apart (#135)
const orcaDevices = computed(() => (props.vm.devices ?? []).filter(d => d.kind !== 'ssh'))
const sshSessions = computed(() => (props.vm.devices ?? []).filter(d => d.kind === 'ssh'))

const { sample } = useHost()
const used = computed(() => memoryInUse(sample.value, props.vm.name))
const limit = computed(() => (typeof props.vm.memory_mib === 'number' ? mibAsGib(props.vm.memory_mib) : null))
const agents = computed(() => {
  const counts = agentCounts(props.vm)
  if (counts === null) return null
  return counts.map(c => (te(`vms.agents.${c.key}`) ? t(`vms.agents.${c.key}`, { n: c.n }) : `${c.n} ${c.key}`))
})

const disk = computed(() => props.vm.system_disk ?? null)
const diskSince = computed(() => formatTime(disk.value?.since, locale.value))

// why the last automatic Reset did not happen (Activity), while one is due: the newest Reset
// entry of the last 14 days (an extra: unreadable, the Reset due mark stands on its own)
const resets = useResource('activity', {
  params: () => ({ kinds: ['reset'], vm: props.vm.name, search: '', since: '-14d', lines: 1 }),
  enabled: () => !!props.vm.reset_due,
  extra: true,
})
const postponed = computed(() => {
  const last = props.vm.reset_due ? resets.data.value?.entries?.[0] : undefined
  return last?.action === 'reset.postponed' ? last.reason ?? 'unknown' : null
})
const postponedText = computed(() => {
  const r = postponed.value
  if (!r) return null
  return t('vm.overview.resetPostponed', { reason: te(`vm.overview.reasons.${r}`) ? t(`vm.overview.reasons.${r}`) : r })
})
</script>

<template>
  <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" data-testid="vm-overview">
    <!-- state and memory in use -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2" data-testid="overview-state">
      <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
        {{ t('vm.overview.state') }}
      </h3>
      <div class="flex flex-wrap items-center gap-2">
        <VmStateBadge :state="props.vm.state" />
        <span v-if="props.vm.address" class="font-mono text-xs text-muted">{{ props.vm.address }}</span>
      </div>
      <p class="text-sm" data-testid="overview-memory">
        <!-- a margin, not a space: the whitespace before a <template> is dropped -->
        <span class="me-1 text-muted">{{ t('vm.overview.memory') }}:</span>
        <template v-if="used !== null && limit !== null">
          {{ t('vm.overview.memoryUsed', { used: gib(used), limit }) }}
        </template>
        <template v-else-if="limit !== null">
          {{ t('vm.overview.memoryLimit', { limit }) }}
        </template>
        <template v-else>
          —
        </template>
      </p>
    </section>

    <!-- agents and devices -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2">
      <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
        {{ t('vm.overview.agents') }}
      </h3>
      <p class="text-sm" data-testid="overview-agents">
        <template v-if="agents === null">
          {{ t('vms.agents.unknown') }}
        </template>
        <template v-else-if="!agents.length">
          {{ t('vms.agents.none') }}
        </template>
        <template v-else>
          {{ agents.join(' · ') }}
        </template>
      </p>
      <h3 class="pt-1 text-xs font-medium uppercase tracking-wide text-dimmed">
        {{ t('vm.overview.devices') }}
      </h3>
      <div class="text-sm" data-testid="overview-devices">
        <span v-if="props.vm.devices == null" class="text-muted">{{ t('vms.unknown') }}</span>
        <span v-else-if="!orcaDevices.length" class="text-muted">{{ t('vm.overview.noDevices') }}</span>
        <ul v-else class="space-y-0.5">
          <li v-for="d in orcaDevices" :key="d.address" class="flex flex-wrap items-baseline gap-x-2">
            <span class="font-mono text-xs">{{ d.address }}</span>
            <span class="text-xs text-muted">{{ t('vm.overview.connections', d.connections) }}</span>
          </li>
        </ul>
      </div>
      <template v-if="sshSessions.length">
        <h3 class="pt-1 text-xs font-medium uppercase tracking-wide text-dimmed">
          {{ t('vm.overview.sshSessions') }}
        </h3>
        <ul class="space-y-0.5 text-sm" data-testid="overview-ssh-sessions">
          <li v-for="d in sshSessions" :key="d.address" class="flex flex-wrap items-baseline gap-x-2">
            <UBadge color="neutral" variant="subtle" size="sm" label="SSH" />
            <span class="font-mono text-xs">{{ d.address }}</span>
            <span class="text-xs text-muted">{{ t('vm.overview.connections', d.connections) }}</span>
          </li>
        </ul>
      </template>
    </section>

    <!-- System disk -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2" data-testid="overview-disk">
      <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
        {{ t('vm.overview.systemDisk') }}
      </h3>
      <div class="flex flex-wrap items-center gap-2 text-sm">
        <span v-if="typeof disk?.age_days === 'number'">{{ t('vms.diskAge', disk.age_days) }}</span>
        <span v-else class="text-muted">{{ t('vm.overview.noDisk') }}</span>
        <UBadge v-if="props.vm.reset_due" color="warning" variant="soft" size="sm" :label="t('vms.resetDue')" data-testid="overview-reset-due" />
      </div>
      <p v-if="diskSince" class="text-xs text-muted">
        {{ t('vm.overview.diskSince', { date: diskSince }) }}
      </p>
      <p v-if="disk?.build" class="text-xs text-muted">
        {{ t('vm.overview.fromBuild', { image: disk.image ?? props.vm.image ?? '', build: disk.build }) }}
      </p>
      <p v-if="postponedText" class="text-xs text-warning" data-testid="overview-postponed">
        {{ postponedText }}
      </p>
    </section>

    <!-- the rest of the record -->
    <section class="rounded-lg border border-default bg-default p-4 sm:col-span-2 xl:col-span-3">
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm sm:grid-cols-[auto_1fr_auto_1fr]">
        <dt class="text-muted">
          {{ t('vm.overview.dataDisk') }}
        </dt>
        <dd>{{ typeof props.vm.data_disk_gib === 'number' ? t('vm.overview.gib', { n: props.vm.data_disk_gib }) : '—' }}</dd>
        <dt class="text-muted">
          {{ t('vm.overview.network') }}
        </dt>
        <dd class="font-mono text-xs leading-5">
          {{ props.vm.network ?? '—' }} · {{ t('vm.overview.port', { port: props.vm.orca_port ?? '—' }) }}
        </dd>
        <dt class="text-muted">
          {{ t('vm.overview.owners') }}
        </dt>
        <dd class="break-words">
          {{ props.vm.github_owners?.length ? props.vm.github_owners.join(', ') : t('vm.overview.noOwners') }}
        </dd>
        <dt class="text-muted">
          {{ t('vm.overview.created') }}
        </dt>
        <dd>{{ formatTime(props.vm.created as string | undefined, locale) ?? '—' }}</dd>
      </dl>
    </section>

  </div>
</template>
