<script setup lang="ts">
// What the owner changes about a VM (the Configuration tab), each with its dialog: memory
// limit (VmMemoryDialog), Container image cleanup, hold time (its own or the Setting's,
// VmHoldTimeDialog), Image and Build (pin, what the next Reset brings; VmImageDialog) with the
// versions of the tools in the VM (VmVersions, from GET /images), its VM variables (VmEnvDialog)
// and the names of its secrets (set, replaced or removed in VmSecretDialog, never shown).
import type { Vm } from '~/utils/live'

const props = defineProps<{ vm: Vm }>()
const { t } = useI18n()

const imageOpen = ref(false)
const memoryOpen = ref(false)
const cleanupOpen = ref(false)
const holdOpen = ref(false)
const envOpen = ref(false)
const env = computed(() => Object.entries(props.vm.env ?? {}).filter(([, v]) => typeof v === 'string'))
const refused = computed(() => new Set(Array.isArray(props.vm.env_refused) ? props.vm.env_refused : []))
// the names of its secrets only: the value of none ever reaches the Control Room
const secrets = computed(() => (Array.isArray(props.vm.secrets) ? props.vm.secrets.filter(n => typeof n === 'string') : []))
const secretsRefused = computed(() => new Set(Array.isArray(props.vm.secrets_refused) ? props.vm.secrets_refused : []))
const secretOpen = ref(false)
const secretName = ref<string | null>(null)
const secretMode = ref<'set' | 'remove'>('set')
function openSecret(name: string | null, mode: 'set' | 'remove') {
  secretName.value = name
  secretMode.value = mode
  secretOpen.value = true
}

const limit = computed(() => (typeof props.vm.memory_mib === 'number' ? mibAsGib(props.vm.memory_mib) : null))
const cleanup = computed(() => containerImageCleanup(props.vm))
const holdText = computed(() => {
  const hold = holdTime(props.vm)
  if (!hold) return '—'
  const seconds = hold.seconds ? t('vm.overview.holdSeconds', { seconds: hold.seconds }) : t('vm.overview.holdNone')
  return `${seconds} (${t(hold.own ? 'vm.overview.holdOwn' : 'vm.overview.holdSetting')})`
})
</script>

<template>
  <div class="grid gap-3 lg:grid-cols-2" data-testid="vm-config">
    <!-- how the VM behaves: memory limit, Container image cleanup, hold time -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2 lg:col-span-2" data-testid="config-behaviour">
      <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
        {{ t('vm.config.behaviour') }}
      </h3>
      <div class="grid gap-3 sm:grid-cols-3">
        <div class="flex flex-col items-start gap-1.5">
          <p class="text-sm" data-testid="config-memory-limit">
            <span class="text-muted">{{ t('vm.config.memoryLimit') }}:</span>
            {{ limit !== null ? t('vm.overview.gib', { n: limit }) : '—' }}
          </p>
          <UButton
            size="xs"
            color="neutral"
            variant="outline"
            icon="i-lucide-memory-stick"
            :label="t('vm.memory.change')"
            :aria-label="t('vm.memory.title', { name: props.vm.name })"
            data-testid="memory-change"
            @click="memoryOpen = true"
          />
        </div>
        <div class="flex flex-col items-start gap-1.5">
          <p class="text-sm" data-testid="overview-container-image-cleanup">
            <span class="text-muted">{{ t('vm.overview.containerImageCleanup') }}:</span>
            {{ cleanup.enabled ? t('vm.overview.containerImageCleanupAfter', { days: cleanup.days }) : t('vm.overview.containerImageCleanupOff') }}
          </p>
          <UButton
            size="xs"
            color="neutral"
            variant="outline"
            icon="i-lucide-images"
            :label="t('vm.containerImageCleanup.change')"
            :aria-label="t('vm.containerImageCleanup.title', { name: props.vm.name })"
            data-testid="container-image-cleanup-change"
            @click="cleanupOpen = true"
          />
        </div>
        <div class="flex flex-col items-start gap-1.5">
          <p class="text-sm" data-testid="overview-hold-time">
            <span class="text-muted">{{ t('vm.overview.holdTime') }}:</span>
            {{ holdText }}
          </p>
          <UButton
            size="xs"
            color="neutral"
            variant="outline"
            icon="i-lucide-hourglass"
            :label="t('vm.holdTime.change')"
            :aria-label="t('vm.holdTime.title', { name: props.vm.name })"
            data-testid="hold-time-change"
            @click="holdOpen = true"
          />
        </div>
      </div>
    </section>

    <!-- Image and Build -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2 lg:col-span-2" data-testid="overview-image">
      <div class="flex items-center justify-between gap-2">
        <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
          {{ t('vm.overview.image') }}
        </h3>
        <UButton size="xs" color="neutral" variant="outline" icon="i-lucide-package" :label="t('vm.image.change')" data-testid="image-change" @click="imageOpen = true" />
      </div>
      <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt class="text-muted">
          {{ t('vm.overview.imageName') }}
        </dt>
        <dd class="font-mono">
          {{ props.vm.image ?? '—' }}
        </dd>
        <dt class="text-muted">
          {{ t('vm.overview.currentBuild') }}
        </dt>
        <dd class="font-mono">
          {{ props.vm.image_build ?? t('vm.overview.noBuild') }}
        </dd>
        <dt class="text-muted">
          {{ t('vm.overview.pin') }}
        </dt>
        <dd data-testid="overview-pin">
          <span v-if="props.vm.build_pin" class="font-mono">{{ props.vm.build_pin }}</span>
          <span v-else class="text-muted">{{ t('vm.overview.noPin') }}</span>
        </dd>
        <dt class="text-muted">
          {{ t('vm.overview.nextReset') }}
        </dt>
        <dd class="flex flex-wrap items-center gap-2" data-testid="overview-next-reset">
          <span class="font-mono">{{ props.vm.next_build ?? '—' }}</span>
          <UBadge
            v-if="props.vm.reset_changes_build"
            color="info"
            variant="soft"
            size="sm"
            :label="t('vm.overview.resetChanges')"
            data-testid="overview-reset-changes"
          />
          <span v-else-if="props.vm.next_build" class="text-xs text-muted">{{ t('vm.overview.resetSame') }}</span>
        </dd>
      </dl>
      <VmVersions :vm="props.vm" />
    </section>

    <!-- VM variables -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2" data-testid="overview-env">
      <div class="flex items-center justify-between gap-2">
        <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
          {{ t('vm.env.heading') }}
        </h3>
        <UButton
          size="xs"
          color="neutral"
          variant="outline"
          icon="i-lucide-variable"
          :label="t('vm.env.change')"
          :aria-label="t('vm.env.title', { name: props.vm.name })"
          data-testid="env-change"
          @click="envOpen = true"
        />
      </div>
      <p v-if="!env.length" class="text-sm text-muted" data-testid="overview-env-none">
        {{ t('vm.env.none') }}
      </p>
      <dl v-else class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm" data-testid="overview-env-list">
        <template v-for="[name, value] in env" :key="name">
          <dt class="font-mono text-xs leading-5">
            {{ name }}
          </dt>
          <dd class="font-mono text-xs leading-5 break-all">
            {{ value }}
            <span v-if="refused.has(name)" class="font-sans text-warning" :data-testid="`overview-env-refused-${name}`">
              {{ t('vm.env.refused') }}
            </span>
          </dd>
        </template>
      </dl>
    </section>

    <!-- Secrets: names only, set, replace or remove, never read -->
    <section class="rounded-lg border border-default bg-default p-4 space-y-2" data-testid="overview-secrets">
      <div class="flex items-center justify-between gap-2">
        <h3 class="text-xs font-medium uppercase tracking-wide text-dimmed">
          {{ t('vm.secrets.heading') }}
        </h3>
        <UButton
          size="xs"
          color="neutral"
          variant="outline"
          icon="i-lucide-key-round"
          :label="t('vm.secrets.add')"
          :aria-label="t('vm.secrets.titleAdd', { name: props.vm.name })"
          data-testid="secret-add"
          @click="openSecret(null, 'set')"
        />
      </div>
      <p v-if="!secrets.length" class="text-sm text-muted" data-testid="overview-secrets-none">
        {{ t('vm.secrets.none') }}
      </p>
      <ul v-else class="space-y-1 text-sm" data-testid="overview-secrets-list">
        <li v-for="name in secrets" :key="name" class="flex flex-wrap items-center gap-x-4 gap-y-1" :data-testid="`overview-secret-${name}`">
          <span class="font-mono text-xs leading-5">{{ name }}</span>
          <span class="font-mono text-xs leading-5 text-muted" aria-hidden="true">{{ t('vm.secrets.hidden') }}</span>
          <span v-if="secretsRefused.has(name)" class="text-xs text-warning" :data-testid="`overview-secret-refused-${name}`">
            {{ t('vm.secrets.refused') }}
          </span>
          <span class="ml-auto flex gap-1">
            <UButton
              size="xs"
              color="neutral"
              variant="ghost"
              :label="t('vm.secrets.replace')"
              :aria-label="t('vm.secrets.titleReplace', { name: props.vm.name, secret: name })"
              :data-testid="`secret-replace-${name}`"
              @click="openSecret(name, 'set')"
            />
            <UButton
              size="xs"
              color="error"
              variant="ghost"
              :label="t('vm.secrets.remove')"
              :aria-label="t('vm.secrets.titleRemove', { name: props.vm.name, secret: name })"
              :data-testid="`secret-remove-${name}`"
              @click="openSecret(name, 'remove')"
            />
          </span>
        </li>
      </ul>
    </section>

    <VmImageDialog v-model:open="imageOpen" :vm="props.vm" />
    <VmMemoryDialog v-model:open="memoryOpen" :vm="props.vm" />
    <VmContainerImageCleanupDialog v-model:open="cleanupOpen" :vm="props.vm" />
    <VmHoldTimeDialog v-model:open="holdOpen" :vm="props.vm" />
    <VmEnvDialog v-model:open="envOpen" :vm="props.vm" />
    <VmSecretDialog v-model:open="secretOpen" :vm="props.vm" :secret="secretName" :mode="secretMode" />
  </div>
</template>
