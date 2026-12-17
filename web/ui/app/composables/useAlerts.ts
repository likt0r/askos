// The Alerts of every VM, read from the resource `alerts` (one copy per VM): the Alerts panel
// lists them and the Watchlist page counts the open ones in its tab, from the same copies.
import type { AlertGroup, VmAlert } from '~/utils/access'

export function useAlerts() {
  const { vms, loaded: vmsLoaded } = useVms()
  const vmNames = computed(() => vms.value.map(v => v.name))
  const each = useResourceEach('alerts', { params: () => vmNames.value.map(vm => ({ vm })) })
  const alerts = computed<VmAlert[]>(() => each.value.flatMap((r) => {
    const vm = (r.params as { vm: string }).vm
    const groups = r.data.value
    return (Array.isArray(groups) ? groups : []).map((a: AlertGroup) => ({ ...a, vm }))
  }))
  // the VM list is known and every VM's Alerts were read (or could not be) once; a VM that comes
  // later is read while the others stay on screen
  const everyRead = computed(() => each.value.every(r => !r.loading.value))
  const readOnce = ref(false)
  watch(everyRead, (all) => { if (all && vmsLoaded.value) readOnce.value = true }, { immediate: true })
  const loaded = computed(() => vmsLoaded.value && (readOnce.value || everyRead.value))
  const loading = computed(() => each.value.some(r => r.fetching.value))
  /** the open ones: not yet marked as seen */
  const unseen = computed(() => alerts.value.filter(a => !a.seen))
  return { each, alerts, loaded, loading, unseen }
}
