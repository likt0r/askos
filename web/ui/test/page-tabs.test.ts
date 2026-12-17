// The parts every page shares: the tab row (components/PageTabs: tabs that switch in place or
// links, a count, a mark, arrow keys), the open tab kept in the address (composables/useTabQuery),
// what a page puts into the top bar (components/PageBar) and the icon-only button with its
// tooltip (components/IconButton).
import { mountSuspended } from '@nuxt/test-utils/runtime'
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { UApp } from '#components'
import IconButton from '~/components/IconButton.vue'
import PageBar from '~/components/PageBar.vue'
import PageTabs from '~/components/PageTabs.vue'
import type { PageTab } from '~/components/PageTabs.vue'
import { PAGE_BAR, PAGE_BAR_ACTIONS, PAGE_BAR_INFO } from '~/utils/pageBar'
import { fakeApi, SIGNED_IN } from './fakes'
import { setUp, tearDown } from './vm-helpers'

let unmount: (() => void) | null = null
beforeEach(async () => {
  await setUp()
  // a session, so that a route is not answered with the sign-in page
  fakeApi({ 'GET /session': SIGNED_IN })
})
afterEach(() => {
  unmount?.()
  unmount = null
  tearDown()
})

/** Under UApp, as in the app: tooltips need its provider. */
function inApp(render: () => ReturnType<typeof h>) {
  return defineComponent({ setup: () => () => h(UApp, null, { default: render }) })
}

const ITEMS: PageTab[] = [
  { key: 'alerts', label: 'Alerts', icon: 'i-lucide-siren', count: 2 },
  { key: 'check', label: 'Check', icon: 'i-lucide-search-check' },
  { key: 'feeds', label: 'Feeds', icon: 'i-lucide-rss', mark: 'error', markLabel: 'A Feed failed' },
]

async function tabs(items: PageTab[], first = items[0]!.key) {
  const open = ref(first)
  const wrapper = await mountSuspended(inApp(() => h(PageTabs, { 'items': items, 'label': 'Sections', 'modelValue': open.value, 'onUpdate:modelValue': (v: string | undefined) => { open.value = v ?? '' } })))
  unmount = () => wrapper.unmount()
  const tab = (key: string) => wrapper.find(`[data-testid="tab-${key}"]`)
  return { wrapper, open, tab }
}

describe('page tabs', () => {
  it('switches in place: one tab selected, the others out of the Tab order', async () => {
    const { wrapper, open, tab } = await tabs(ITEMS)
    expect(wrapper.find('[role="tablist"]').attributes('aria-label')).toBe('Sections')
    expect(wrapper.findAll('[role="tab"]').map(t => [t.text().replace(/\s+/g, ' ').trim(), t.attributes('aria-selected'), t.attributes('tabindex')]))
      .toEqual([['Alerts 2', 'true', '0'], ['Check', 'false', '-1'], ['Feeds', 'false', '-1']])
    await tab('check').trigger('click')
    expect(open.value).toBe('check')
    expect(tab('check').attributes('data-active')).toBe('true')
    expect(tab('alerts').attributes('data-active')).toBe('false')
  })

  it('shows a count above 0 and a mark with what it says', async () => {
    const { wrapper, tab } = await tabs([{ ...ITEMS[0]!, count: 0 }, ITEMS[1]!, ITEMS[2]!])
    expect(wrapper.find('[data-testid="tab-alerts-count"]').exists()).toBe(false)
    expect(tab('feeds').find('[data-testid="tab-feeds-mark"]').attributes('aria-label')).toBe('A Feed failed')
    expect(wrapper.find('[data-testid="tab-check-mark"]').exists()).toBe(false)
  })

  it('moves with the arrow keys, Home and End, around the ends', async () => {
    const { open, tab } = await tabs(ITEMS)
    await tab('alerts').trigger('keydown', { key: 'ArrowRight' })
    expect(open.value).toBe('check')
    await tab('check').trigger('keydown', { key: 'End' })
    expect(open.value).toBe('feeds')
    await tab('feeds').trigger('keydown', { key: 'ArrowRight' })
    expect(open.value).toBe('alerts')
    await tab('alerts').trigger('keydown', { key: 'ArrowLeft' })
    expect(open.value).toBe('feeds')
    await tab('feeds').trigger('keydown', { key: 'Home' })
    expect(open.value).toBe('alerts')
    // any other key is left alone
    await tab('alerts').trigger('keydown', { key: 'a' })
    expect(open.value).toBe('alerts')
  })

  it('shows an icon on every tab', async () => {
    const { wrapper } = await tabs(ITEMS)
    for (const t of wrapper.findAll('[role="tab"]')) expect(t.find('svg, .iconify').exists(), t.text()).toBe(true)
  })

  it('scrolls sideways: a fade where more tabs lie, and the open tab brought into view', async () => {
    const { wrapper, tab } = await tabs(ITEMS)
    // the bar is what scrolls (nothing is laid out here: the rule that lets it)
    expect(wrapper.find('[data-testid="page-tabs"] > div').classes()).toContain('overflow-x-auto')
    // happy-dom lays nothing out: a row of 600 in a bar of 300, the last tab at 500 to 600
    const bar = wrapper.find('[data-testid="page-tabs"] > div').element as HTMLElement
    Object.defineProperties(bar, { scrollWidth: { value: 600 }, clientWidth: { value: 300 } })
    bar.getBoundingClientRect = () => ({ left: 0, right: 300 }) as DOMRect
    tab('alerts').element.getBoundingClientRect = () => ({ left: 0 - bar.scrollLeft, right: 100 - bar.scrollLeft }) as DOMRect
    tab('feeds').element.getBoundingClientRect = () => ({ left: 500 - bar.scrollLeft, right: 600 - bar.scrollLeft }) as DOMRect
    const fades = () => wrapper.findAll('[data-testid="page-tabs"] > span').map(s => (s.element as HTMLElement).style.display !== 'none')
    await wrapper.find('[data-testid="page-tabs"] > div').trigger('scroll')
    expect(fades()).toEqual([false, true])
    await tab('feeds').trigger('click')
    await flushPromises()
    expect(bar.scrollLeft).toBe(300)
    expect(fades()).toEqual([true, false])
    await tab('alerts').trigger('click')
    await flushPromises()
    expect(bar.scrollLeft).toBe(0)
    expect(fades()).toEqual([false, true])
  })

  it('renders links for tabs with a target and marks the one of this address', async () => {
    const items: PageTab[] = [
      { key: 'vms', label: 'VMs', icon: 'i-lucide-server', to: '/vms' },
      { key: 'settings', label: 'Settings', icon: 'i-lucide-settings', to: '/settings' },
    ]
    const wrapper = await mountSuspended(inApp(() => h(PageTabs, { items, label: 'Pages' })), { route: '/settings' })
    unmount = () => wrapper.unmount()
    await flushPromises()
    expect(wrapper.find('nav').attributes('aria-label')).toBe('Pages')
    expect(wrapper.find('[role="tab"]').exists()).toBe(false)
    const links = wrapper.findAll('a')
    expect(links.map(a => [a.attributes('href'), a.attributes('aria-current') ?? null])).toEqual([['/vms', null], ['/settings', 'page']])
  })
})

describe('the open tab in the address', () => {
  async function page(route: string) {
    let tab!: ReturnType<typeof useTabQuery>
    const wrapper = await mountSuspended(defineComponent({
      setup() {
        tab = useTabQuery(['host', 'images', 'services'])
        return () => h('div', tab.value)
      },
    }), { route })
    unmount = () => wrapper.unmount()
    await flushPromises()
    return { wrapper, tab }
  }

  it('opens the first tab without one, and the first for a tab it does not know', async () => {
    expect((await page('/system')).tab.value).toBe('host')
    unmount?.()
    expect((await page('/system?tab=nope')).tab.value).toBe('host')
  })

  it('opens the tab of a link and writes a switch into the address, keeping the rest of it', async () => {
    const { tab } = await page('/system?tab=images&vm=work')
    expect(tab.value).toBe('images')
    const route = useRouter().currentRoute
    tab.value = 'services'
    await vi.waitFor(() => expect(route.value.query).toEqual({ tab: 'services', vm: 'work' }))
    expect(tab.value).toBe('services')
    // the first tab is the address without one
    tab.value = 'host'
    await vi.waitFor(() => expect(route.value.query).toEqual({ vm: 'work' }))
    expect(route.value.path).toBe('/system')
    expect(tab.value).toBe('host')
  })
})

describe('page bar', () => {
  const content = () => h(PageBar, null, { info: () => h('span', { 'data-testid': 'info' }, '2 VMs'), actions: () => h('button', { 'data-testid': 'action' }, 'New VM') })

  it('puts a page\'s facts and actions into the shell\'s top bar', async () => {
    const root = document.createElement('div')
    document.body.appendChild(root)
    const wrapper = await mountSuspended(defineComponent({
      setup() {
        provide(PAGE_BAR, true)
        return () => h('div', [h('header', [h('div', { id: PAGE_BAR_INFO }), h('div', { id: PAGE_BAR_ACTIONS })]), h('main', [content()])])
      },
    }), { attachTo: root })
    unmount = () => {
      wrapper.unmount()
      root.remove()
    }
    await flushPromises()
    expect(wrapper.find(`#${PAGE_BAR_INFO} [data-testid="info"]`).text()).toBe('2 VMs')
    expect(wrapper.find(`#${PAGE_BAR_ACTIONS} [data-testid="action"]`).text()).toBe('New VM')
    expect(wrapper.find('main [data-testid="action"]').exists()).toBe(false)
  })

  it('shows them in place where there is no shell', async () => {
    const wrapper = await mountSuspended(defineComponent({ setup: () => () => h('main', [content()]) }))
    unmount = () => wrapper.unmount()
    await flushPromises()
    expect(wrapper.find('main [data-testid="info"]').text()).toBe('2 VMs')
    expect(wrapper.find('main [data-testid="action"]').text()).toBe('New VM')
  })
})

describe('icon button', () => {
  it('names itself: the label is the accessible name, and what is passed on reaches the button', async () => {
    const wrapper = await mountSuspended(inApp(() => h(IconButton, { 'icon': 'i-lucide-refresh-cw', 'label': 'Read the list again', 'data-testid': 'refresh' })))
    unmount = () => wrapper.unmount()
    const button = wrapper.find('[data-testid="refresh"]')
    expect(button.element.tagName).toBe('BUTTON')
    expect(button.attributes('aria-label')).toBe('Read the list again')
    expect(button.text()).toBe('')
    // and says so to the eye: its tooltip
    expect(document.body.querySelector('[role="tooltip"]')).toBeNull()
    await button.trigger('focus')
    await flushPromises()
    expect(document.body.querySelector('[role="tooltip"]')?.textContent).toContain('Read the list again')
  })
})
