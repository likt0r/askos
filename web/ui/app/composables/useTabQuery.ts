// A page's open tab, kept in the address (?tab=…): a link opens a tab, a reload keeps it, and
// Back returns to the tab before (a switch is a step in the history, as with the VM detail's tabs).
// The first key is the default and stays out of the address; an unknown value falls back to it.
import type { MaybeRefOrGetter, WritableComputedRef } from 'vue'

export function useTabQuery(keys: MaybeRefOrGetter<string[]>): WritableComputedRef<string> {
  const route = useRoute()
  const router = useRouter()
  return computed({
    get() {
      const known = toValue(keys)
      const tab = route.query.tab
      return typeof tab === 'string' && known.includes(tab) ? tab : known[0] ?? ''
    },
    set(key) {
      const { tab: _tab, ...rest } = route.query
      void router.push({ path: route.path, query: key === toValue(keys)[0] ? rest : { ...rest, tab: key }, hash: route.hash })
    },
  })
}
