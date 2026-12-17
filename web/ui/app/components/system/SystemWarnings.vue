<script setup lang="ts">
// What the Host lacks for its maintenance (the `services` event's warnings, by stable code, also
// the ones this UI does not know). Above the System tabs, in every one, like the Host reboot
// notice: they are lasting notices, not part of the Services list.
const { t, te } = useI18n()
const system = useSystem()

interface Warning { code: string, message: string }
const warnings = computed<Warning[]>(() => {
  const w = system.warnings.value
  return Array.isArray(w)
    ? w.filter((x): x is Warning => typeof (x as Warning)?.code === 'string' && typeof (x as Warning)?.message === 'string')
    : []
})

/** A warning in the user's language; one this UI does not know yet in the server's English. */
function warningText(w: Warning) {
  const key = `system.services.warnings.${w.code}`
  return te(`${key}.title`)
    ? { title: t(`${key}.title`), description: t(`${key}.description`) }
    : { title: w.message, description: '' }
}
</script>

<template>
  <UAlert
    v-for="w in warnings"
    :key="w.code"
    color="warning"
    variant="subtle"
    icon="i-lucide-triangle-alert"
    :title="warningText(w).title"
    :description="warningText(w).description || undefined"
    data-testid="services-warning"
    :data-code="w.code"
  />
</template>
