<script setup lang="ts">
// What a page puts into the shell's top bar: facts beside the title (#info, a count, a state)
// and its own actions (#actions). The top bar is the one place for both on every page.
// Outside the shell (a page mounted alone) they show in place.
// The targets are looked up once this component is mounted, not by a Teleport `defer`: a page
// that renders while its tree is not in the document yet (Suspense) would not find them.
const inShell = inject(PAGE_BAR, false)
const info = shallowRef<HTMLElement | null>(null)
const actions = shallowRef<HTMLElement | null>(null)
// in the shell nothing shows before the lookup, so nothing jumps from the page into the bar;
// a target that is not there after it (a shell without a top bar) leaves its part in place
const looked = ref(!inShell)
onMounted(() => {
  info.value = document.getElementById(PAGE_BAR_INFO)
  actions.value = document.getElementById(PAGE_BAR_ACTIONS)
  looked.value = true
})
</script>

<template>
  <Teleport v-if="info" :to="info">
    <slot name="info" />
  </Teleport>
  <slot v-else-if="looked" name="info" />
  <Teleport v-if="actions" :to="actions">
    <slot name="actions" />
  </Teleport>
  <slot v-else-if="looked" name="actions" />
</template>
