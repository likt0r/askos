<script setup lang="ts">
// The VM's own hold time (#39), like `agentbox set-hold-time` and `unset-hold-time`: how long its
// proxy holds a connection to a destination that is not allowed, so it can be allowed meanwhile,
// in place of the Setting hold_seconds, in its range (0 refuses at once). Without its own the
// Setting applies. The proxy takes a change without a restart, for connections it holds from then on.
import type { Vm } from '~/utils/live'

const props = defineProps<{ vm: Pick<Vm, 'name' | 'hold_seconds' | 'hold_seconds_effective'> }>()
const open = defineModel<boolean>('open', { default: false })
const { t } = useI18n()
const toast = useToast()

const RANGE = SETTING_SPECS.hold_seconds as { min: number, max: number }
const own = ref(false)
const value = ref<string | number>('')
const set = useChange('setHoldTime', { form: true })
const remove = useChange('removeHoldTime', { form: true })
const saving = computed(() => set.busy.value || remove.busy.value)
const failure = computed(() => set.shown.value ?? remove.shown.value)
const current = computed(() => (typeof props.vm.hold_seconds === 'number' ? props.vm.hold_seconds : null))
// what applies without the VM's own: known while the VM has none
const setting = computed(() => (current.value === null && typeof props.vm.hold_seconds_effective === 'number' ? props.vm.hold_seconds_effective : null))

watch(open, (v) => {
  if (!v) return
  own.value = current.value !== null
  value.value = current.value ?? setting.value ?? ''
  set.reset()
  remove.reset()
})

const seconds = computed(() => wholeNumber(value.value, RANGE.min, RANGE.max))
const inputError = computed(() => (own.value && typeof seconds.value !== 'number' ? t('vm.holdTime.invalid', RANGE) : null))
const ready = computed(() => {
  if (saving.value) return false
  if (!own.value) return current.value !== null
  return typeof seconds.value === 'number' && seconds.value !== current.value
})

async function save() {
  if (!ready.value) return
  const name = props.vm.name
  const done = own.value
    ? await set.run({ vm: name, seconds: seconds.value as number })
    : await remove.run(name)
  if (!done.ok) return
  open.value = false
  toast.add({ title: t('vm.holdTime.saved', { name }), color: 'success', icon: 'i-lucide-check' })
}
</script>

<template>
  <UModal
    v-model:open="open"
    :title="t('vm.holdTime.title', { name: props.vm.name })"
    :description="t('vm.holdTime.text', { name: props.vm.name })"
    :dismissible="!saving"
    :close="!saving"
  >
    <template #body>
      <form class="space-y-4" data-testid="hold-time-dialog" novalidate @submit.prevent="save">
        <USwitch v-model="own" :label="t('vm.holdTime.own')" :disabled="saving" data-testid="hold-time-own" />
        <UFormField
          v-if="own"
          :label="t('vm.holdTime.seconds')"
          :help="inputError ? undefined : t('vm.holdTime.secondsHelp', RANGE)"
          :error="inputError ?? undefined"
        >
          <UInput v-model="value" inputmode="numeric" class="w-full" :disabled="saving" data-testid="hold-time-seconds">
            <template #trailing>
              <span class="text-xs text-muted">s</span>
            </template>
          </UInput>
        </UFormField>
        <p v-else class="text-sm text-muted" data-testid="hold-time-setting">
          {{ setting !== null ? t('vm.holdTime.settingNow', { seconds: setting }) : t('vm.holdTime.setting') }}
        </p>
        <UAlert
          color="info"
          variant="subtle"
          icon="i-lucide-info"
          :title="t('vm.holdTime.applies')"
          data-testid="hold-time-applies"
        />
        <ChangeFailure :error="failure" data-testid="hold-time-error" />
        <div class="flex flex-wrap justify-end gap-2">
          <UButton color="neutral" variant="ghost" :label="t('vm.confirm.cancel')" :disabled="saving" @click="open = false" />
          <UButton
            type="submit"
            :label="t('vm.holdTime.save')"
            :loading="saving"
            :disabled="!ready"
            data-testid="hold-time-save"
          />
        </div>
      </form>
    </template>
  </UModal>
</template>
