<script setup lang="ts">
// The Workflow grant of one VM (ADR 0027): for a few minutes the GitHub tokens it gets for one
// repository may also change that repository's workflows. Allow it for a repository of one of
// the VM's GitHub owners and a chosen time, or end it early. Only the owner sets it, here or on
// the Host; nothing in the VM can.
import type { Vm, WorkflowGrant } from '~/utils/live'

const props = defineProps<{ vm: Vm }>()
const { t } = useI18n()
const toast = useToast()
const when = useWhen()
const now = useNow(5000)

const CHOICES = [5, 15, 30, 60]
const minutes = ref(5)
const owners = computed(() => props.vm.github_owners ?? [])
// with one GitHub owner the repository starts with it
const repository = ref(owners.value.length === 1 ? `${owners.value[0]}/` : '')
// allowing has its form (repository and time); ending is one button, whose failure is a toast
const allowing = useChange('allowWorkflows', { form: true })
const ending = useChange('endWorkflows', { failed: () => t('access.workflows.endFailed') })
const busy = computed(() => allowing.busy.value || ending.busy.value)
/** the grant from our own change, until the VM object catches up; false: ended */
const override = ref<WorkflowGrant | false | null>(null)

const typed = computed(() => repository.value.trim())
/** why the typed repository cannot be sent, in the UI's words; null when it can (or is empty) */
const problem = computed(() => {
  if (!typed.value) return null
  if (!GITHUB_REPOSITORY.test(typed.value)) return t('access.workflows.notRepository')
  if (!ownerAllowed(typed.value, owners.value)) return t('access.workflows.notOwner', { owner: typed.value.split('/')[0] })
  return null
})

const grant = computed<{ repository: string, until: number } | null>(() => {
  const g = override.value === null ? props.vm.workflow_grant ?? null : override.value || null
  const until = g ? Date.parse(g.until) : NaN
  return g && Number.isFinite(until) && until > now.value ? { repository: g.repository, until } : null
})

watch(() => JSON.stringify(props.vm.workflow_grant ?? null), () => { override.value = null })

async function allow() {
  if (!typed.value || problem.value) return
  ending.reset()
  const r = await allowing.run({ vm: props.vm.name, repository: typed.value, minutes: minutes.value })
  if (!r.ok) return
  const data = r.data as { repository?: string, until?: string } | null
  const until = typeof data?.until === 'string' && Number.isFinite(Date.parse(data.until))
    ? data.until
    : new Date(Date.now() + minutes.value * 60000).toISOString()
  override.value = { repository: data?.repository ?? typed.value, until }
  toast.add({ color: 'warning', icon: 'i-lucide-workflow', title: t('access.workflows.allowed', { vm: props.vm.name, repository: override.value.repository, until: when.at(until) }) })
}

async function end() {
  allowing.reset()
  const r = await ending.run(props.vm.name)
  if (!r.ok) return
  override.value = false
  const ended = (r.data as { ended?: boolean } | null)?.ended !== false
  toast.add({ color: 'success', icon: 'i-lucide-shield-check', title: t(ended ? 'access.workflows.ended' : 'access.workflows.notRunning', { vm: props.vm.name }) })
}
</script>

<template>
  <section class="rounded-lg border border-default p-4" :class="grant ? 'border-warning/60 bg-warning/5' : ''" data-testid="workflow-grant" :data-active="!!grant">
    <div class="flex flex-wrap items-start gap-3">
      <UIcon :name="grant ? 'i-lucide-workflow' : 'i-lucide-shield-check'" class="mt-0.5 size-5 shrink-0" :class="grant ? 'text-warning' : 'text-muted'" />
      <div class="min-w-0 flex-1 space-y-1">
        <h3 class="font-medium text-highlighted">
          {{ t('access.workflows.title') }}
        </h3>
        <p v-if="grant" class="text-sm" data-testid="workflow-grant-state">
          {{ t('access.workflows.active', { repository: grant.repository, until: when.at(grant.until / 1000), span: when.span((grant.until - now) / 1000) }) }}
        </p>
        <p class="text-sm text-muted">
          {{ t('access.workflows.explain') }}
        </p>
        <p class="text-sm text-muted">
          {{ t('access.workflows.tokenStays') }} {{ t('access.workflows.appPermission') }}
        </p>
      </div>
      <UButton
        v-if="grant"
        color="warning"
        variant="solid"
        icon="i-lucide-shield-check"
        :label="t('access.workflows.end')"
        :loading="busy"
        data-testid="workflow-grant-end"
        @click="end"
      />
    </div>
    <p v-if="!grant && !owners.length" class="mt-3 text-sm text-muted" data-testid="workflow-grant-no-owners">
      {{ t('access.workflows.noOwners') }}
    </p>
    <form v-else-if="!grant" class="mt-3 space-y-3" novalidate @submit.prevent="allow">
      <UFormField :label="t('access.workflows.repository')" name="workflow-repository" :help="problem ? undefined : t('access.workflows.ownersHint', { owners: owners.join(', ') })" :error="problem ?? undefined">
        <UInput
          v-model="repository"
          :placeholder="t('access.workflows.placeholder')"
          autocomplete="off"
          spellcheck="false"
          class="w-full max-w-md font-mono"
          data-testid="workflow-grant-repository"
        />
      </UFormField>
      <div class="flex flex-wrap items-center gap-2">
        <span class="text-sm text-muted">{{ t('access.workflows.for') }}</span>
        <div class="flex flex-wrap gap-1" role="radiogroup" :aria-label="t('access.workflows.for')">
          <UButton
            v-for="m in CHOICES"
            :key="m"
            role="radio"
            :aria-checked="minutes === m"
            size="sm"
            :color="minutes === m ? 'primary' : 'neutral'"
            :variant="minutes === m ? 'solid' : 'outline'"
            :label="when.span(m * 60)"
            :data-minutes="m"
            @click="minutes = m"
          />
        </div>
        <UButton
          type="submit"
          color="warning"
          variant="outline"
          icon="i-lucide-workflow"
          :label="t('access.workflows.allow')"
          :loading="busy"
          :disabled="!typed || !!problem"
          data-testid="workflow-grant-allow"
        />
      </div>
    </form>
    <ChangeFailure :error="allowing.shown.value" class="mt-3" />
  </section>
</template>
