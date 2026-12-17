// The app shell against a fake backend: pages need a session, the VM list follows the
// stream, the connection state is visible, drops are retried, sign-out.
import { flushPromises } from '@vue/test-utils'
import { resourcesForTests } from '~/utils/resources'
import { mountSuspended } from '@nuxt/test-utils/runtime'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { UApp } from '#components'
import ConnectionStatus from '~/components/ConnectionStatus.vue'
import LanguageSwitch from '~/components/LanguageSwitch.vue'
import SignOutButton from '~/components/SignOutButton.vue'
import App from '~/app.vue'
import { resetSessionForTests } from '~/composables/useSession'
import { resetLiveForTests } from '~/composables/useLive'
import { fakeApi, FakeEventSource, SIGNED_IN, SIGNED_OUT, vm } from './fakes'

beforeEach(async () => {
  resetSessionForTests()
  resetLiveForTests()
  FakeEventSource.reset()
  vi.stubGlobal('EventSource', FakeEventSource)
  await useNuxtApp().$i18n.setLocale('en')
})
afterEach(() => {
  // unmounted too: an app left mounted follows every later navigation of the file
  while (apps.length) apps.pop()!.unmount()
  while (hosts.length) hosts.pop()!.remove()
  resetLiveForTests()
  resetSessionForTests()
})

// attached to the document: a page's top-bar content is teleported to an id the document must find
const hosts: HTMLElement[] = []
const apps: { unmount: () => void }[] = []
async function mountApp(route: string) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  hosts.push(host)
  const wrapper = await mountSuspended(App, { route, attachTo: host })
  apps.push(wrapper)
  return wrapper
}

function rows(wrapper: Awaited<ReturnType<typeof mountSuspended>>) {
  return wrapper.findAll('[data-testid="vm-row"]').map(r => [r.attributes('data-vm'), r.find('[data-testid="vm-state"]').attributes('data-state')])
}

function connection(wrapper: Awaited<ReturnType<typeof mountSuspended>>) {
  return wrapper.find('[data-testid="connection-status"]').attributes('data-connection')
}

describe('app shell', () => {
  it('sends a visitor without a session to the sign-in page, keeping the deep link', async () => {
    fakeApi({ 'GET /session': SIGNED_OUT })
    await mountApp('/vms/work/log')
    await flushPromises()
    const route = useRouter().currentRoute.value
    expect(route.path).toBe('/sign-in')
    expect(route.query.redirect).toBe('/vms/work/log')
    expect(FakeEventSource.instances).toHaveLength(0)
  })

  it('puts the host bar at the foot of the page, below the page area', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms')
    await flushPromises()
    const main = wrapper.find('main').element
    const bar = wrapper.find('[data-testid="host-bar"]').element
    expect(main.compareDocumentPosition(bar) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // siblings in the shell's column: the page area scrolls, the bar stays
    expect(bar.parentElement).toBe(main.parentElement)
    expect(bar.nextElementSibling).toBeNull()
  })

  it('names the top bar\'s lone icons and the way back from a VM in tooltips', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms/work/overview')
    await flushPromises()
    const tip = async (selector: string) => {
      const el = wrapper.find(selector)
      await el.trigger('focus')
      await flushPromises()
      const text = [...document.body.querySelectorAll('[role="tooltip"]')].map(t => t.textContent).join(' ')
      await el.trigger('blur')
      await flushPromises()
      return text
    }
    expect(await tip('[data-testid="vms-back"]')).toContain('All VMs')
    expect(await tip('[data-sidebar="collapse"], [data-slot="collapse"], button[aria-label*="sidebar" i]')).toContain('Collapse or expand the sidebar')
  })

  it('shows the navigation and the live VM list', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms')
    await flushPromises()
    for (const [id, label] of [['vms', 'VMs'], ['allowlist', 'Allowlist'], ['watchlist', 'Watchlist'], ['activity', 'Activity'], ['system', 'System'], ['settings', 'Settings']]) {
      expect(wrapper.find(`[data-testid="nav-${id}"]`).text()).toContain(label)
    }
    expect(wrapper.find('[data-testid="host-bar"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="vms-loading"]').exists()).toBe(true)
    expect(connection(wrapper)).toBe('connecting')

    const es = FakeEventSource.last
    expect(es.url).toBe('/api/v1/events')
    es.emit('hello', { stream: 'ab12cd34', resumed: false })
    es.emit('watch', { running: true, since: 't', restarts: 0, last_exit: null })
    es.emit('state', { vms: [vm('work'), vm('priv', 'paused', { network: 2 })], problems: [] })
    await flushPromises()
    expect(connection(wrapper)).toBe('live')
    expect(rows(wrapper)).toEqual([['work', 'running'], ['priv', 'paused']])
    expect(wrapper.find('[data-testid="vm-count"]').text()).toBe('2 VMs')

    // one VM changes: its row updates without reloading
    es.emit('vm', vm('priv', 'running', { network: 2, agents: { working: 2, waiting: 1 } }))
    await flushPromises()
    expect(rows(wrapper)).toEqual([['work', 'running'], ['priv', 'running']])
    expect(wrapper.find('[data-vm="priv"]').text()).toContain('2 working · 1 waiting')
    expect(wrapper.find('[data-vm="priv"]').text()).toContain('no device')

    // SSH sessions count apart from the devices connected to the Orca port
    es.emit('vm', vm('priv', 'running', { network: 2, devices: [{ address: '192.0.2.36', kind: 'orca', connections: 2 },
      { address: '192.0.2.36', kind: 'ssh', connections: 1 }, { address: '192.0.2.7', kind: 'ssh', connections: 1 }] }))
    await flushPromises()
    expect(wrapper.find('[data-vm="priv"]').text()).toContain('one device · 2 SSH sessions')

    // filter
    await wrapper.find('[data-testid="vm-filter"] input, input[data-testid="vm-filter"]').setValue('pri')
    expect(rows(wrapper)).toEqual([['priv', 'running']])
  })

  it('puts the count and New VM into the top bar, and the problems with VMs above the list', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms')
    await flushPromises()
    const es = FakeEventSource.last
    es.emit('hello', { stream: 'ab12cd34', resumed: false })
    es.emit('state', { vms: [vm('work'), vm('priv', 'paused', { network: 2 })], problems: [{ vm: 'broken', problem: 'record is unreadable' }] })
    await flushPromises()
    expect(wrapper.find('#page-bar-info [data-testid="vm-count"]').text()).toBe('2 VMs')
    expect(wrapper.find('#page-bar-actions [data-testid="vm-create"]').text()).toContain('New VM')
    expect(wrapper.find('main [data-testid="vm-count"]').exists()).toBe(false)
    expect(wrapper.find('main [data-testid="vm-create"]').exists()).toBe(false)

    // the problems come before the filter and the list, in the page
    const problems = wrapper.find('main [data-testid="vm-problems"]')
    expect(problems.text()).toContain('broken')
    expect(problems.text()).toContain('record is unreadable')
    const before = (a: Element, b: Element) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
    expect(before(problems.element, wrapper.find('[data-testid="vm-filter"]').element)).toBe(true)
    expect(before(problems.element, wrapper.find('[data-testid="vm-row"]').element)).toBe(true)
    // the filter stays above the list
    expect(before(wrapper.find('[data-testid="vm-filter"]').element, wrapper.find('[data-testid="vm-row"]').element)).toBe(true)
  })

  it('names each control of the collapsed sidebar footer in a tooltip', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const host = document.createElement('div')
    document.body.appendChild(host)
    hosts.push(host)
    const wrapper = await mountSuspended(defineComponent({
      setup: () => () => h(UApp, null, { default: () => [h(ConnectionStatus, { collapsed: true }), h(LanguageSwitch, { collapsed: true }), h(SignOutButton, { collapsed: true })] }),
    }), { attachTo: host })
    await flushPromises()
    // only icons show; a focused control shows its name
    expect(wrapper.find('[data-testid="sign-out"]').text()).toBe('')
    for (const [testid, name] of [['sign-out', 'Sign out'], ['language-toggle', 'Language'], ['connection-status', 'Not connected']] as const) {
      await wrapper.find(`[data-testid="${testid}"]`).trigger('focus')
      await vi.waitFor(() => expect(document.body.querySelector('[role="tooltip"]')?.textContent, testid).toContain(name))
      await wrapper.find(`[data-testid="${testid}"]`).trigger('blur')
    }
    wrapper.unmount()
  })

  it('shows a dropped connection, reconnects, and says when agentbox watch is not running', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms')
    await flushPromises()
    FakeEventSource.last.emit('hello', { stream: 'x', resumed: false })
    FakeEventSource.last.emit('state', { vms: [vm('work')], problems: [] })
    await flushPromises()
    expect(wrapper.find('[data-testid="connection-notice"]').exists()).toBe(false)

    FakeEventSource.last.fail()        // e.g. 503 while the backend restarts
    await flushPromises()
    expect(connection(wrapper)).toBe('reconnecting')
    const notice = wrapper.find('[data-testid="connection-notice"]')
    expect(notice.text()).toContain('The live connection dropped')
    expect(rows(wrapper)).toEqual([['work', 'running']])     // still shown, marked as possibly stale

    // "Retry now"
    await notice.find('button').trigger('click')
    expect(FakeEventSource.instances).toHaveLength(2)
    FakeEventSource.last.emit('hello', { stream: 'y', resumed: false })
    FakeEventSource.last.emit('watch', { running: false, since: null, restarts: 3, last_exit: 1 })
    await flushPromises()
    expect(connection(wrapper)).toBe('live')
    expect(wrapper.find('[data-testid="connection-notice"]').text()).toContain('agentbox watch')
  })

  it('goes to the sign-in page when the stream ends with the session', async () => {
    let signedIn = true
    fakeApi({ 'GET /session': () => (signedIn ? SIGNED_IN : SIGNED_OUT) })
    await mountApp('/vms/work')
    await flushPromises()
    FakeEventSource.last.emit('hello', { stream: 'x', resumed: false })
    signedIn = false
    FakeEventSource.last.fail()        // 401
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/sign-in'))
    const route = useRouter().currentRoute.value
    expect(route.query).toMatchObject({ redirect: '/vms/work/overview', expired: '1' })
    expect(FakeEventSource.last.closed).toBe(true)
  })

  it('shows a VM with its tabs, and an unknown one as missing', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const wrapper = await mountApp('/vms/work')
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/vms/work/overview'))
    FakeEventSource.last.emit('hello', { stream: 'x', resumed: false })
    FakeEventSource.last.emit('state', { vms: [vm('work')], problems: [] })
    await flushPromises()
    expect(wrapper.find('[data-testid="vm-crumb"]').text()).toContain('work')
    const tabs = wrapper.find('[data-testid="page-tabs"]').text()
    for (const tab of ['Overview', 'Web', 'Access', 'Configuration', 'Log', 'Pair']) expect(tabs).toContain(tab)
    expect(wrapper.find('[data-testid="vm-overview"]').exists()).toBe(true)

    await useRouter().push('/vms/nope/log')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="vm-not-found"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="vm-not-found"]').text()).toContain('There is no VM named “nope”.')
  })

  it('signs out with the CSRF header and forgets the live state', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'DELETE /session': { status: 200, body: { authenticated: false } } })
    const wrapper = await mountApp('/vms')
    await flushPromises()
    FakeEventSource.last.emit('hello', { stream: 'x', resumed: false })
    FakeEventSource.last.emit('state', { vms: [vm('work')], problems: [] })
    const cache = resourcesForTests().client.getQueryCache()
    expect(cache.find({ queryKey: ['vms'] })?.state.data).toBeDefined()
    await wrapper.find('[data-testid="sign-out"]').trigger('click')
    await flushPromises()
    const del = api.calls.find(c => c.method === 'DELETE')!
    expect(del.path).toBe('/session')
    expect(del.headers['x-agentbox']).toBe('1')
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/sign-in'))
    expect(FakeEventSource.last.closed).toBe(true)
    // no server data left: the cache of before is empty
    expect(cache.getAll()).toEqual([])
  })
})
