<script setup lang="ts">
// A page's tabs: one row that scrolls sideways when it does not fit, with a fade at each
// edge where more tabs lie, and the open tab always in view. A tab with `to` is a link (the
// VM detail's nested pages); the others switch `v-model` (see useTabQuery). A page's panel
// carries role="tabpanel" and aria-labelledby="tab-<key>".
export interface PageTab {
  key: string
  label: string
  icon: string
  to?: string
  /** a count beside the label, shown when above 0 */
  count?: number
  /** a dot beside the label: something in this tab needs a look; `markLabel` says what */
  mark?: 'warning' | 'error'
  markLabel?: string
}

const props = defineProps<{ items: PageTab[], label: string }>()
const active = defineModel<string>()
const route = useRoute()

const links = computed(() => props.items.some(tab => tab.to))
// a trailing slash is the same address
const path = computed(() => route.path.replace(/(.)\/+$/, '$1'))
const current = computed(() => (links.value ? props.items.find(tab => tab.to === path.value)?.key : active.value))

// `bar` scrolls, `row` holds the tabs and is as wide as they are
const bar = ref<HTMLElement | null>(null)
const row = ref<HTMLElement | null>(null)
const more = reactive({ left: false, right: false })

function measure() {
  const el = bar.value
  if (!el) return
  more.left = el.scrollLeft > 1
  more.right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1
}

// sideways only, by the row's own scroll: scrollIntoView would also move the page when the
// row is out of view (a window resized while the page is scrolled down)
function reveal() {
  const el = bar.value
  const tab = el?.querySelector<HTMLElement>('[data-active="true"]')
  if (el && tab) {
    const box = el.getBoundingClientRect()
    const at = tab.getBoundingClientRect()
    if (at.left < box.left) el.scrollLeft += at.left - box.left
    else if (at.right > box.right) el.scrollLeft += at.right - box.right
  }
  measure()
}

let observer: ResizeObserver | undefined
onMounted(() => {
  if (bar.value && row.value && typeof ResizeObserver !== 'undefined') {
    // the row's width changes after the first paint (fonts and icons arrive, a count appears):
    // the open tab is brought into view again, else a tab opened by its address stays cut off
    observer = new ResizeObserver(reveal)
    observer.observe(bar.value)
    observer.observe(row.value)
  }
  reveal()
})
onBeforeUnmount(() => observer?.disconnect())
watch([current, () => props.items.length], () => nextTick(reveal))

// arrow keys move between tabs that switch in place (the tabs pattern); links follow Tab
function onKey(event: KeyboardEvent, index: number) {
  if (links.value) return
  const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key]
  const to = event.key === 'Home' ? 0 : event.key === 'End' ? props.items.length - 1 : step === undefined ? -1 : (index + step + props.items.length) % props.items.length
  const tab = props.items[to]
  if (!tab) return
  event.preventDefault()
  active.value = tab.key
  nextTick(() => bar.value?.querySelector<HTMLElement>(`#tab-${tab.key}`)?.focus())
}

const tabClass = 'inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap border-b-2 px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-primary'
function stateClass(tab: PageTab) {
  return current.value === tab.key ? 'border-primary text-highlighted' : 'border-transparent text-muted hover:text-highlighted'
}
</script>

<template>
  <div class="relative" data-testid="page-tabs">
    <div ref="bar" class="overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" @scroll.passive="measure">
      <component
        :is="links ? 'nav' : 'div'"
        ref="row"
        :role="links ? undefined : 'tablist'"
        :aria-label="props.label"
        class="flex w-max min-w-full gap-1 shadow-[inset_0_-1px_0_var(--ui-border)]"
      >
        <template v-for="(tab, index) in props.items" :key="tab.key">
          <NuxtLink
            v-if="tab.to"
            :id="`tab-${tab.key}`"
            :to="tab.to"
            :aria-current="current === tab.key ? 'page' : undefined"
            :class="[tabClass, stateClass(tab)]"
            :data-testid="`tab-${tab.key}`"
            :data-active="current === tab.key ? 'true' : 'false'"
          >
            <UIcon :name="tab.icon" class="size-4 shrink-0" />
            {{ tab.label }}
            <UBadge v-if="tab.count" color="error" variant="subtle" size="sm" :label="String(tab.count)" :data-testid="`tab-${tab.key}-count`" />
            <UTooltip v-if="tab.mark" :text="tab.markLabel">
              <span class="size-2 shrink-0 rounded-full" :class="tab.mark === 'error' ? 'bg-error' : 'bg-warning'" role="img" :aria-label="tab.markLabel" :data-testid="`tab-${tab.key}-mark`" />
            </UTooltip>
          </NuxtLink>
          <button
            v-else
            :id="`tab-${tab.key}`"
            type="button"
            role="tab"
            :aria-selected="current === tab.key"
            :tabindex="current === tab.key ? 0 : -1"
            :class="[tabClass, stateClass(tab)]"
            :data-testid="`tab-${tab.key}`"
            :data-active="current === tab.key ? 'true' : 'false'"
            @click="active = tab.key"
            @keydown="onKey($event, index)"
          >
            <UIcon :name="tab.icon" class="size-4 shrink-0" />
            {{ tab.label }}
            <UBadge v-if="tab.count" color="error" variant="subtle" size="sm" :label="String(tab.count)" :data-testid="`tab-${tab.key}-count`" />
            <UTooltip v-if="tab.mark" :text="tab.markLabel">
              <span class="size-2 shrink-0 rounded-full" :class="tab.mark === 'error' ? 'bg-error' : 'bg-warning'" role="img" :aria-label="tab.markLabel" :data-testid="`tab-${tab.key}-mark`" />
            </UTooltip>
          </button>
        </template>
      </component>
    </div>
    <span v-show="more.left" class="pointer-events-none absolute inset-y-0 left-0 w-8 bg-linear-to-r from-(--ui-bg) to-transparent" aria-hidden="true" />
    <span v-show="more.right" class="pointer-events-none absolute inset-y-0 right-0 w-8 bg-linear-to-l from-(--ui-bg) to-transparent" aria-hidden="true" />
  </div>
</template>
