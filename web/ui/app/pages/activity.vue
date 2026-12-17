<script setup lang="ts">
// Activity (#15): one timeline of everything that happened, live. The filter row stays in view
// while the list scrolls (the shell's <main> scrolls): it sticks at the top of that area's content,
// below its padding. So it has an opaque background, reaches over the padding at both sides
// (-mx and the same as padding) and covers the band of padding above it (before:), else the
// list would show through above and beside it. Not on a low screen (a phone held sideways),
// where the row would leave the list too little room.
definePageMeta({ titleKey: 'nav.activity' })
const { t } = useI18n()
const { vms } = useVms()
const { filter, timeline, entries, truncated, retentionDays, loading, showMore, lines } = useActivity()
const MAX_LINES = ACTIVITY_MAX_LINES

const vmNames = computed(() => {
  const names = new Set(vms.value.map(v => v.name))
  for (const e of entries.value) if (e.vm) names.add(e.vm)
  if (filter.vm) names.add(filter.vm)
  return [...names].sort()
})
const filtered = computed(() => filter.kinds.length > 0 || !!filter.vm || !!filter.search.trim())
</script>

<template>
  <div class="mx-auto flex w-full max-w-6xl flex-col gap-4" data-testid="activity-page">
    <div class="top-0 z-10 -mx-4 border-b border-default bg-default px-4 pb-3 before:absolute before:inset-x-0 before:bottom-full before:h-4 before:bg-default sm:-mx-6 sm:px-6 sm:before:h-6 [@media(min-height:600px)]:sticky" data-testid="activity-sticky">
      <ActivityFilters v-model="filter" :vms="vmNames" />
    </div>

    <ReadFailure :resource="timeline" data-testid="activity-error" />
    <!-- a failed read with nothing to show: the failure says it all -->
    <template v-if="!timeline.error.value || entries.length">
      <p v-if="loading && !entries.length" class="text-sm text-muted" data-testid="activity-loading">
        {{ t('activity.loading') }}
      </p>
      <p v-else-if="!entries.length" class="rounded-lg border border-dashed border-default p-8 text-center text-sm text-muted" data-testid="activity-empty">
        {{ filtered ? t('activity.noMatch') : t('activity.empty') }}
      </p>
      <ActivityList v-else :entries="entries" />
    </template>

    <div v-if="truncated" class="flex flex-wrap items-center gap-3 text-sm text-muted" data-testid="activity-truncated">
      <span>{{ t('activity.truncated', { n: entries.length }) }}</span>
      <UButton
        v-if="lines < MAX_LINES"
        color="neutral"
        variant="outline"
        size="sm"
        :label="t('activity.more')"
        :loading="loading"
        data-testid="activity-more"
        @click="showMore"
      />
    </div>
    <p v-if="retentionDays" class="text-xs text-dimmed" data-testid="activity-retention">
      {{ t('activity.retention', { days: retentionDays }) }}
    </p>
  </div>
</template>
