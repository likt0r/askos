<script setup lang="ts">
// Something that is not a control but needs a word of explanation (an icon standing for a
// device, a bare number): hovering, focusing or tapping it shows `text`. `label` is the
// accessible name when the content alone does not say it (default: the text).
defineOptions({ inheritAttrs: false })
const props = defineProps<{ text: string, label?: string }>()
// tapping opens it: a touch screen has no hover, and a press would otherwise close it
const open = ref(false)
</script>

<template>
  <UTooltip v-model:open="open" :text="props.text" disable-closing-trigger>
    <button type="button" class="inline-flex cursor-default items-center" :aria-label="props.label ?? props.text" v-bind="$attrs" @click="open = true">
      <slot />
    </button>
  </UTooltip>
</template>
