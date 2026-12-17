<script setup lang="ts">
// A button that shows only an icon: `label` is its tooltip and its accessible name, so no
// icon stands unexplained. Everything else (to, size, color, loading, data-testid, @click)
// goes to the button.
defineOptions({ inheritAttrs: false })
const props = defineProps<{ icon: string, label: string }>()
</script>

<template>
  <UTooltip :text="props.label">
    <UButton :icon="props.icon" :aria-label="props.label" color="neutral" variant="ghost" v-bind="$attrs" />
  </UTooltip>
</template>
