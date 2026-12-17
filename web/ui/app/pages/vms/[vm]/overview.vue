<script setup lang="ts">
// A VM's Overview tab: how it is doing, read only (components/vm/Overview).
const route = useRoute()
const { vms } = useVms()
const vm = computed(() => vms.value.find(v => v.name === String(route.params.vm)))
</script>

<template>
  <VmOverview v-if="vm" :vm="vm" />
</template>
