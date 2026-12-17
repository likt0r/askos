<script setup lang="ts">
// A VM's Configuration tab: what the owner can change about it (components/vm/Configuration).
const route = useRoute()
const { vms } = useVms()
const vm = computed(() => vms.value.find(v => v.name === String(route.params.vm)))
</script>

<template>
  <VmConfiguration v-if="vm" :vm="vm" />
</template>
