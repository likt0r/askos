<script setup lang="ts">
// The Host's key readings in one slim line at the foot of every page: an icon per device
// with its values behind it, the memory each VM uses, and the way to all readings with
// their history (System, Host tab). Icons stand in for words, so each explains itself in a
// tooltip, and so does each value. A reading over its threshold is marked and tints the line.
const { t, te } = useI18n()
const { sample, readings, unavailable } = useHost()

// only names written out here end up in the icon bundle
const ICONS: Record<string, string> = {
  cpu: 'i-lucide-cpu',
  memory: 'i-lucide-memory-stick',
  gpu: 'i-lucide-gpu',
  nvme: 'i-lucide-hard-drive',
}

const groups = computed(() => barGroups(barReadings(readings.value)))
const over = computed(() => overReadings(readings.value))
const memory = computed(() => vmMemory(sample.value?.vms))

function kindName(r: { kind: string }) {
  return te(`host.kind.${r.kind}`) ? t(`host.kind.${r.kind}`) : r.kind
}

function shortName(r: { kind: string }) {
  return te(`host.short.${r.kind}`) ? t(`host.short.${r.kind}`) : r.kind
}

function deviceName(device: string) {
  return te(`hostBar.device.${device}`) ? t(`hostBar.device.${device}`) : device
}

/** What a value is: its kind, the device it was read from, and its threshold once over it. */
function tip(r: (typeof readings.value)[number]) {
  return [
    kindName(r),
    r.device,
    r.over && r.threshold !== null ? t('host.over', { threshold: formatReading(r.threshold, r.unit) }) : null,
  ].filter(Boolean).join(' · ')
}
</script>

<template>
  <section
    class="border-t"
    :class="over.length ? 'border-error bg-error/10' : 'border-default bg-elevated/40'"
    :aria-label="t('hostBar.readings')"
    data-testid="host-bar"
    :data-over="over.length ? 'true' : 'false'"
  >
    <div class="flex items-center gap-x-3 px-4 py-0.5 text-xs sm:px-6">
      <!-- one line: on a narrow screen it scrolls sideways instead of growing -->
      <div class="flex min-w-0 flex-1 items-center gap-x-4 overflow-x-auto whitespace-nowrap [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
        <InfoTip :text="t('hostBar.tip')" class="shrink-0 text-muted" data-testid="host-bar-icon">
          <UIcon name="i-lucide-activity" class="size-3.5" />
        </InfoTip>
        <span v-if="!groups.length" class="text-dimmed" data-testid="host-bar-empty">
          {{ unavailable ? t('host.unavailable.all') : t('host.waiting') }}
        </span>
        <ul v-else class="flex items-center gap-x-4">
          <!-- on a phone the line is longer than the screen: what is over its threshold comes first -->
          <li v-for="g in groups" :key="`${g.device}:${g.readings[0]?.id}`" class="flex items-center gap-x-1.5" :class="g.readings.some(r => r.over) ? 'max-sm:order-first' : ''" data-testid="host-group" :data-device="g.device">
            <InfoTip v-if="ICONS[g.device]" :text="deviceName(g.device)" class="shrink-0 text-dimmed" data-testid="host-device">
              <UIcon :name="ICONS[g.device]!" class="size-3.5" />
            </InfoTip>
            <!-- a width that fits every value: a changing number must not move the others. Its
                 tooltip opens by hover or tap; the Tab key stops at the device's icon only, so the
                 foot of every page is not a dozen stops -->
            <InfoTip
              v-for="r in g.readings"
              :key="r.id"
              :text="tip(r)"
              :label="`${tip(r)}: ${formatReading(r.value, r.unit)}`"
              tabindex="-1"
              class="min-w-[6.5ch] gap-x-1 rounded px-1 tabular-nums"
              :class="r.over ? 'bg-error/15 font-medium text-error' : 'text-highlighted'"
              data-testid="host-chip"
              :data-id="r.id"
              :data-over="r.over ? 'true' : 'false'"
            >
              {{ formatReading(r.value, r.unit) }}
              <span v-if="!ICONS[g.device]" :class="r.over ? '' : 'text-muted'">{{ shortName(r) }}</span>
            </InfoTip>
          </li>
        </ul>
        <p v-if="memory.rows.length" class="flex items-center gap-x-1.5 text-muted" data-testid="host-bar-memory">
          <InfoTip :text="t('hostBar.vmMemory')" class="shrink-0 text-dimmed" data-testid="host-bar-memory-icon">
            <UIcon name="i-lucide-server" class="size-3.5" />
          </InfoTip>
          <template v-for="(row, i) in memory.rows" :key="row.name">
            <span v-if="i" class="text-dimmed" aria-hidden="true">·</span>
            <span class="tabular-nums" data-testid="host-bar-memory-row" :data-vm="row.name" :data-bytes="row.bytes">
              {{ formatHostBytes(row.bytes) }} <span class="font-medium text-highlighted">{{ row.name }}</span>
            </span>
          </template>
        </p>
      </div>
      <IconButton to="/system?tab=host" icon="i-lucide-chart-line" :label="t('hostBar.all')" size="xs" data-testid="host-bar-all" />
    </div>
  </section>
</template>
