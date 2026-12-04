// The dialogs of a list's entries (Allowlist entries, Forbids, the Watchlist, the Legitimate
// domains): one open at a time, for one entry, each sending its own change (useChange). While
// one of the list's changes runs, no dialog closes; a change that succeeds closes its dialog
// with a toast in the view's words. A failure shows in the dialog (`failure`, ChangeFailure).
import { computed, ref, type Ref } from 'vue'
import type { Change } from '~/utils/resources'

/** The view's changes, one per dialog, by the dialog's name. */
export function useEntryDialog<D extends string, E>(changes: Record<D, Change<never, unknown>>) {
  const toast = useToast()
  const dialog = ref(null) as Ref<D | null>
  const target = ref(null) as Ref<E | null>
  const all: Change<never, unknown>[] = Object.values(changes)
  const busy = computed(() => all.some(c => c.busy.value))
  // one dialog is open at a time: its change's failure
  const failure = computed(() => all.map(c => c.shown.value).find(Boolean) ?? null)

  /** The open state of dialog `d`, for its v-model:open: it does not close while a change runs. */
  const dialogOpen = (d: D) => computed({
    get: () => dialog.value === d,
    set: (v: boolean) => { if (!v && !busy.value) dialog.value = null },
  })

  /** Open dialog `d` for entry `e`, without the failure of a change before. */
  function open(d: D, e: E) {
    target.value = e
    for (const c of all) c.reset()
    dialog.value = d
  }

  /** A change sent from the open dialog: once it succeeds, a toast with `text` and the dialog
   * closes; a failure keeps it open. */
  async function done(result: Promise<{ ok: boolean }>, text: string) {
    if (!(await result).ok) return
    toast.add({ color: 'success', icon: 'i-lucide-circle-check', title: text })
    dialog.value = null
  }

  return { target, busy, failure, dialogOpen, open, done }
}
