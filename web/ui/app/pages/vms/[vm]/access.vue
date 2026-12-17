<script setup lang="ts">
// A VM's Access tab: its GitHub owners, its Claude token, its Workflow grant, its SSH access, the
// GitHub tokens it got and the refused requests.
const route = useRoute()
const { vms } = useVms()
const name = computed(() => String(route.params.vm))
const vm = computed(() => vms.value.find(v => v.name === name.value))
</script>

<template>
  <div v-if="vm" class="space-y-4" data-testid="access-tab">
    <div class="grid items-start gap-4 lg:grid-cols-2">
      <AccessGithubOwners :key="`owners-${vm.name}`" :vm="vm" />
      <AccessClaudeToken :key="`claude-${vm.name}`" :vm="vm" />
    </div>
    <AccessWorkflowGrant :key="`workflows-${vm.name}`" :vm="vm" />
    <AccessSshAccess :key="`ssh-${vm.name}`" :vm="vm" />
    <AccessGithubTokens :key="`tokens-${vm.name}`" :vm="vm.name" />
  </div>
</template>
