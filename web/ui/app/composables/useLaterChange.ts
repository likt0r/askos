// A change of a VM that applies later (its memory, its VM variables, a secret): saved from a
// dialog, it reaches the VM at its next start. agentbox's answer says when (`applies`):
// `next_restart` for a VM that runs or is paused, so the dialog stays open and offers the
// Restart; `next_start` or nothing, so the dialog closes with a toast that says so.
import { computed, ref, type Ref } from 'vue'
import type { Vm } from '~/utils/live'
import type { Change, ChangeResult } from '~/utils/resources'

/** When the toast after a save says what it did and when that applies, in the dialog's words. */
export interface LaterWords {
  title: string
  /** the toast's description when it applies at the next start */
  atNextStart: string
}

/** `open` is the dialog's; `changes` are the ones its save may send. `S` is what the dialog
 * shows of a change saved for the next Restart. */
export function useLaterChange<S>(vm: () => Pick<Vm, 'name' | 'state'>, open: Ref<boolean>,
  changes: Change<never, unknown>[]) {
  const { t } = useI18n()
  const toast = useToast()
  const restartVm = useChange('restartVm', { form: true })
  const saving = computed(() => changes.some(c => c.busy.value))
  const restarting = restartVm.busy
  const busy = computed(() => saving.value || restarting.value)
  const failure = computed(() => [...changes, restartVm].map(c => c.shown.value).find(Boolean) ?? null)
  const canRestart = computed(() => lifecycleActions(vm()).restart)
  // the change just saved for a VM that runs or is paused: the dialog then offers the Restart
  const saved = ref(null) as Ref<S | null>

  /** A fresh dialog: no failure, nothing saved. */
  function reset() {
    for (const c of changes) c.reset()
    restartVm.reset()
    saved.value = null
  }

  /** Send the change (not while one runs); once it is saved, the Restart is offered with `shown`
   * as what was saved, or the dialog closes with a toast in `words`. Whether it was saved. */
  async function save(send: () => Promise<ChangeResult<unknown>>, shown: S, words: () => LaterWords) {
    if (busy.value) return false
    const r = await send()
    if (!r.ok) return false
    const applies = (r.data as { applies?: string | null } | null)?.applies
    if (applies === 'next_restart') {
      saved.value = shown
      return true
    }
    open.value = false
    const w = words()
    toast.add({
      title: w.title,
      description: applies === 'next_start' ? w.atNextStart : undefined,
      color: 'success',
      icon: 'i-lucide-check',
    })
    return true
  }

  /** Restart the VM, as offered after a save: the dialog closes with a toast once it did. */
  async function restart() {
    if (busy.value) return
    const name = vm().name
    if (!(await restartVm.run(name)).ok) return
    open.value = false
    toast.add({ title: t('vm.actions.done.restart', { name }), color: 'success', icon: 'i-lucide-check' })
  }

  return { saving, restarting, busy, failure, canRestart, saved, reset, save, restart }
}
