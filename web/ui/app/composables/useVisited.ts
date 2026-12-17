// The tabs a page has opened so far. A tab whose state the owner expects to keep (a typed
// domain and its result, a running build's live log) mounts on first opening and then only
// hides (v-if="visited.has(key)" with v-show); the others mount while they are open.
import type { Ref } from 'vue'

export function useVisited(tab: Ref<string>) {
  const visited = reactive(new Set<string>([tab.value]))
  watch(tab, key => visited.add(key))
  return visited
}
