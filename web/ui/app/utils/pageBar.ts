// The shell's top bar has two places a page fills: facts beside the title and the page's
// own actions (components/PageBar). The shell provides this key, so a page mounted without
// the shell shows both in place.
import type { InjectionKey } from 'vue'

export const PAGE_BAR: InjectionKey<boolean> = Symbol('page-bar')
export const PAGE_BAR_INFO = 'page-bar-info'
export const PAGE_BAR_ACTIONS = 'page-bar-actions'
