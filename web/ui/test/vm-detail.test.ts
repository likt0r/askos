// The VM detail page against a fake backend: the top bar and the tabs, the overview follows
// the stream, the lifecycle actions send the right requests (with the CSRF header) and ask
// first where they destroy something, the Image dialog pins a Build, the memory limit says when it
// applies, create and delete keep the CLI's rules.
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fakeApi, SIGNED_IN, vm } from './fakes'
import { byTestId, click, exists, openApp, setUp, submit, tearDown, text, type } from './vm-helpers'

beforeEach(setUp)
afterEach(tearDown)

const OK = (body: unknown = {}) => ({ status: 200, body })
const WORK = vm('work', 'running', {
  address: '10.77.1.2', memory_mib: 26624, data_disk_gib: 300, github_owners: ['likt0r'], created: '2026-11-01T10:00:00Z',
  image: 'base', build_pin: null, image_build: '20261102-1200', next_build: '20261102-1200',
  system_disk: { since: '2026-10-25T09:00:00Z', age_days: 9, file: 'base-20261020.qcow2', image: 'base', build: '20261020' },
  reset_changes_build: true, reset_due: true,
  agents: { working: 1, waiting: 2 }, devices: [{ address: '192.0.2.36', connections: 2 }],
})
const HOST = { time: 't', readings: [], vms: { work: { memory_bytes: 12.5 * 1024 ** 3 } } }
// the "more actions" menu of the top bar, which Nuxt UI renders into document.body when open
async function openMenu() {
  await byTestId('vm-more').trigger('click')
  await flushPromises()
}
const menuItems = () => [...document.body.querySelectorAll<HTMLElement>('[role="menu"] [data-testid]')].map(el => el.dataset.testid)
const POSTPONED = OK({ entries: [{ action: 'reset.postponed', reason: 'agents-working', kind: 'reset', vm: 'work' }] })

describe('VM overview', () => {
  it('shows state, memory, agents, devices, System disk and why a Reset waits; Image and Build in Configuration', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /activity?kind=reset&vm=work&since=-14d&lines=1': POSTPONED })
    await openApp('/vms/work/overview', [WORK], HOST)
    expect(byTestId('overview-state').find('[data-testid="vm-state"]').attributes('data-state')).toBe('running')
    expect(text('overview-memory')).toContain('12.5 GiB in use of 26 GiB')
    expect(text('overview-agents')).toBe('1 working · 2 waiting')
    expect(text('overview-devices')).toContain('192.0.2.36')
    expect(text('overview-devices')).toContain('2 connections')
    const disk = text('overview-disk')
    expect(disk).toContain('9 days old')
    expect(disk).toContain('Reset due')
    expect(disk).toContain('from Build 20261020 of Image base')
    expect(text('overview-postponed')).toBe('Automatic Reset postponed: agents are working')
    expect(api.calls.some(c => c.path.startsWith('/activity'))).toBe(true)
    // nothing to change here: that is the Configuration tab
    expect(document.body.querySelector('[data-testid="vm-overview"] button:not([data-testid="vm-state"])')).toBeNull()
    expect(exists('overview-image')).toBe(false)
    await useRouter().push(byTestId('tab-config').attributes('href')!)
    await flushPromises()
    expect(text('overview-pin')).toContain('none, always the current Build')
    expect(text('overview-next-reset')).toContain('20261102-1200')
    expect(text('overview-next-reset')).toContain('Reset changes the Build')
    expect(text('config-memory-limit')).toBe('Memory limit: 26 GiB')
    expect(exists('vm-overview')).toBe(false)
  })

  it('says why a Reset waits as soon as its Activity entry comes, without reading again', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /activity?kind=reset&vm=work&since=-14d&lines=1': OK({ entries: [] }) })
    const { es } = await openApp('/vms/work/overview', [WORK])
    expect(exists('overview-postponed')).toBe(false)
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'timer', kind: 'reset', action: 'reset.postponed',
      outcome: 'ok', description: 'postponed', reason: 'agents-working' })
    await flushPromises()
    expect(text('overview-postponed')).toBe('Automatic Reset postponed: agents are working')
    expect(api.calls.filter(c => c.path.startsWith('/activity'))).toHaveLength(1)
  })

  it('names an open SSH session as why a Reset waits, and lists it apart from the Orca connections of the same address', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'GET /activity?kind=reset&vm=work&since=-14d&lines=1':
        OK({ entries: [{ action: 'reset.postponed', reason: 'ssh-connected', kind: 'reset', vm: 'work' }] }),
    })
    await openApp('/vms/work/overview', [{ ...WORK, devices: [{ address: '192.0.2.36', kind: 'orca', connections: 2 },
      { address: '192.0.2.36', kind: 'ssh', connections: 1 }] }])
    expect(text('overview-postponed')).toBe('Automatic Reset postponed: an SSH session is open')
    const devices = byTestId('overview-devices').findAll('li')
    expect(devices).toHaveLength(1)
    expect(devices[0]!.text()).toContain('2 connections')
    const sessions = byTestId('overview-ssh-sessions').findAll('li')
    expect(sessions).toHaveLength(1)
    expect(sessions[0]!.text()).toContain('SSH')
    expect(sessions[0]!.text()).toContain('192.0.2.36')
    expect(sessions[0]!.text()).toContain('one connection')
    expect(document.body.textContent).toContain('SSH sessions')
  })

  it('shows SSH sessions without any Orca device apart, and none without one', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/overview', [{ ...WORK, reset_due: false, devices: [{ address: '192.0.2.7', kind: 'ssh', connections: 3 }] }])
    expect(text('overview-devices')).toBe('none')
    expect(byTestId('overview-ssh-sessions').text()).toContain('192.0.2.7')
    es.emit('vm', { ...WORK, reset_due: false, devices: [] })
    await flushPromises()
    expect(exists('overview-ssh-sessions')).toBe(false)
  })

  it('follows vm events: state, buttons and pin change without reloading', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /activity?kind=reset&vm=work&since=-14d&lines=1': POSTPONED })
    const { es } = await openApp('/vms/work/overview', [WORK])
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').attributes('data-state')).toBe('running')
    expect(byTestId('overview-state').find('[data-testid="vm-state"]').attributes('data-state')).toBe('running')
    expect(exists('action-pause')).toBe(true)
    expect(exists('action-start')).toBe(false)

    es.emit('vm', { ...WORK, state: 'paused', build_pin: '20261020', next_build: '20261020', reset_changes_build: false, reset_due: false, agents: {} })
    await flushPromises()
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').attributes('data-state')).toBe('paused')
    expect(byTestId('overview-state').find('[data-testid="vm-state"]').attributes('data-state')).toBe('paused')
    expect(exists('action-pause')).toBe(false)
    expect(text('action-start')).toBe('Wake')
    expect(exists('overview-reset-due')).toBe(false)
    expect(exists('overview-postponed')).toBe(false)
    expect(text('overview-agents')).toBe('none')
    expect(text('vm-image')).toBe('base @ 20261020')

    await useRouter().push('/vms/work/config')
    await flushPromises()
    expect(text('overview-pin')).toBe('20261020')
    expect(text('overview-next-reset')).toContain('the Build it runs now')

    es.emit('vm', { ...WORK, state: 'stopped' })
    await flushPromises()
    expect(text('action-start')).toBe('Start')
  })
})

describe('the VM detail page', () => {
  const TABS = [['overview', 'Overview'], ['web', 'Web'], ['access', 'Access'], ['config', 'Configuration'], ['log', 'Log'], ['pair', 'Pair']]
  const tabs = () => [...byTestId('page-tabs').element.querySelectorAll<HTMLAnchorElement>('a[data-testid^="tab-"]')]

  it('marks the Web tab while Open web is on and the Access tab while a Workflow grant is active, in every tab', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const soon = new Date(Date.now() + 15 * 60000).toISOString()
    const past = new Date(Date.now() - 60000).toISOString()
    const { es } = await openApp('/vms/work/overview', [{ ...WORK, open_web_until: soon, workflow_grant: { repository: 'likt0r/askos', until: soon } }])
    expect(byTestId('tab-web-mark').attributes('aria-label')).toBe('Open web is on')
    expect(byTestId('tab-access-mark').attributes('aria-label')).toBe('A Workflow grant is active')
    // over, or never on: no mark
    es.emit('state', { vms: [{ ...WORK, open_web_until: past, workflow_grant: null }], problems: [] })
    await flushPromises()
    expect(exists('tab-web-mark')).toBe(false)
    expect(exists('tab-access-mark')).toBe(false)
  })

  it('marks the open tab also for an address with a trailing slash', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config/', [WORK])
    expect(exists('vm-config')).toBe(true)
    expect(byTestId('tab-config').attributes('data-active')).toBe('true')
  })

  it('opens on the Overview tab', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work', [{ ...WORK, reset_due: false }])
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/vms/work/overview'))
    await flushPromises()
    expect(exists('vm-overview')).toBe(true)
    expect(byTestId('tab-overview').attributes('data-active')).toBe('true')
    expect(byTestId('tab-overview').attributes('aria-current')).toBe('page')
  })

  it('has six tabs in order, each a link to its page, the open one marked', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    expect(byTestId('page-tabs').find('nav').attributes('aria-label')).toBe('VM sections')
    expect(tabs().map(a => [a.dataset.testid, a.textContent!.trim(), a.getAttribute('href')]))
      .toEqual(TABS.map(([key, label]) => [`tab-${key}`, label, `/vms/work/${key}`]))
    expect(tabs().filter(a => a.dataset.active === 'true').map(a => a.dataset.testid)).toEqual(['tab-config'])
    expect(byTestId('page-tabs').element.querySelector('[role="tablist"], [role="tab"]')).toBeNull()
    await useRouter().push(byTestId('tab-log').attributes('href')!)
    await flushPromises()
    expect(tabs().filter(a => a.dataset.active === 'true').map(a => a.dataset.testid)).toEqual(['tab-log'])
  })

  it('in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/vms/work/overview', [{ ...WORK, reset_due: false }])
    expect(tabs().map(a => a.textContent!.trim())).toEqual(['Übersicht', 'Web', 'Zugriff', 'Konfiguration', 'Log', 'Koppeln'])
    expect(byTestId('vm-more').attributes('aria-label')).toBe('Weitere Aktionen')
    await useNuxtApp().$i18n.setLocale('en')
  })

  it('puts the state, the Image and the actions into the top bar, without a title or back link of its own', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false, build_pin: '20261020' }])
    const info = byTestId('page-bar-info')
    expect(info.find('[data-testid="vm-state"]').text()).toBe('Running')
    expect(info.find('[data-testid="vm-image"]').text()).toBe('base @ 20261020')
    const actions = byTestId('page-bar-actions')
    expect(actions.find('[data-testid="vm-actions"]').exists()).toBe(true)
    for (const id of ['action-pause', 'action-restart', 'action-reset', 'action-focus', 'vm-more'])
      expect(actions.find(`[data-testid="${id}"]`).exists()).toBe(true)
    // Delete is in the menu, not beside Pause
    expect(exists('action-delete')).toBe(false)
    expect(byTestId('vm-more').attributes('aria-label')).toBe('More actions')
    expect(byTestId('vm-more').attributes('aria-haspopup')).toBe('menu')
    expect(text('vm-crumb')).toContain('work')
    expect(byTestId('vms-back').attributes('href')).toBe('/vms')
    expect(byTestId('vm-detail').find('h2').exists()).toBe(false)
    expect(exists('overview-toggle')).toBe(false)
  })

  it('keeps Delete in the "more actions" menu, and below xl Restart, Reset and Focus too', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }, vm('priv', 'paused', { network: 2 })])
    // from xl up beside Pause, below xl hidden there
    for (const id of ['action-restart', 'action-reset', 'action-focus', 'action-focus-off'])
      expect(byTestId(id).classes()).toContain('max-xl:hidden')
    expect(byTestId('action-pause').classes()).not.toContain('max-xl:hidden')
    await openMenu()
    expect(menuItems()).toEqual(['menu-restart', 'menu-reset', 'menu-focus', 'menu-focus-off', 'action-delete'])
    for (const id of ['menu-restart', 'menu-reset', 'menu-focus', 'menu-focus-off'])
      expect(byTestId(id).classes()).toContain('xl:hidden')
    expect(byTestId('action-delete').classes()).not.toContain('xl:hidden')
    expect(text('action-delete')).toBe('Delete')
  })

  it('offers only what the state allows in the menu', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [{ ...WORK, state: 'stopped', reset_due: false }])
    await openMenu()
    expect(menuItems()).toEqual(['menu-reset', 'menu-focus', 'action-delete'])
  })

  it('restarts from the menu, asked first like the button', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/restart': OK() })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await openMenu()
    await click('menu-restart')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
    await submit('restart-dialog')
    expect(api.calls.filter(c => c.path === '/vms/work/restart')).toHaveLength(1)
  })

  it('shows on the menu\'s button that an action started from the menu runs (below xl its own button is hidden)', async () => {
    let answer!: (a: ReturnType<typeof OK>) => void
    fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/focus': () => new Promise<ReturnType<typeof OK>>((resolve) => { answer = resolve }) })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    const spinning = () => byTestId('vm-more').find('.animate-spin').exists()
    expect(spinning()).toBe(false)
    await openMenu()
    await click('menu-focus')
    expect(spinning()).toBe(true)
    answer(OK())
    await flushPromises()
    expect(spinning()).toBe(false)
  })

  it.each(['overview', 'web', 'access', 'config', 'log', 'pair'])('shows the Alert that paused it and a VM that does not respond above the tabs, in %s', async (tab) => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const PAUSED = { ...WORK, state: 'paused', agents: null, reset_due: false,
      paused_by_alert: { time: '2026-11-19T10:15:00Z', domain: 'upload.exfil.example', signals: ['exfil'] } }
    const { es } = await openApp(`/vms/work/${tab}`, [PAUSED])
    const detail = byTestId('vm-detail').element
    const tabsRow = byTestId('page-tabs').element
    const before = (el: Element) => (el.compareDocumentPosition(tabsRow) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0
    expect(detail.contains(byTestId('vm-paused-by-alert').element)).toBe(true)
    expect(before(byTestId('vm-paused-by-alert').element)).toBe(true)
    es.emit('vm', { ...WORK, state: 'not_responding', reset_due: false, agents: null,
      responding: { guest_agent: false, orca: false, since: null }, failed_wakes: { count: 0, last: null, address: null } })
    await flushPromises()
    expect(before(byTestId('vm-not-responding').element)).toBe(true)
  })
})

describe('a VM that does not respond (#54)', () => {
  const SINCE = '2026-11-04T18:15:02Z'
  const LAST = '2026-11-05T08:14:00Z'
  const STUCK = {
    ...WORK, state: 'not_responding', reset_due: false, agents: null,
    responding: { guest_agent: false, orca: false, since: SINCE },
    failed_wakes: { count: 12, last: LAST, address: '192.0.2.36' },
  }
  // as useWhen().at shows a time: without the date on the same day
  const at = (iso: string) => {
    const d = new Date(iso)
    const sameDay = d.toDateString() === new Date().toDateString()
    return new Intl.DateTimeFormat('en', sameDay ? { timeStyle: 'short' } : { dateStyle: 'medium', timeStyle: 'short' }).format(d)
  }

  it('says what does not answer, since when, the failed connections, and what to do', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [STUCK])
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').text()).toBe('Not responding')
    const alert = byTestId('vm-not-responding')
    expect(alert.attributes('data-what')).toBe('system')
    expect(alert.text()).toContain('The system did not boot: neither Orca nor the guest agent answers.')
    expect(text('not-responding-since')).toBe(`No answer since ${at(SINCE)}.`)
    expect(text('not-responding-wakes')).toBe(`12 connection attempts failed, the last at ${at(LAST)}.`)
    expect(text('not-responding-hint')).toBe('Restart the VM first. If it stays like this, Reset it: the System disk is replaced, the Data disk stays.')
    // Restart and Reset, not Start
    expect(exists('action-restart')).toBe(true)
    expect(exists('action-reset')).toBe(true)
    expect(exists('action-start')).toBe(false)
    expect(exists('action-pause')).toBe(false)
  })

  it('tells a system that runs without Orca, and leaves out what it does not know', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [{ ...STUCK, responding: { guest_agent: true, orca: false, since: null },
      failed_wakes: { count: 1, last: LAST, address: null } }])
    expect(byTestId('vm-not-responding').text()).toContain('The system runs, but Orca does not answer.')
    expect(exists('not-responding-since')).toBe(false)
    expect(text('not-responding-wakes')).toBe(`One connection attempt failed, at ${at(LAST)}.`)
  })

  it('in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/vms/work/web', [{ ...STUCK, failed_wakes: { count: 0, last: null, address: null } }])
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').text()).toBe('Antwortet nicht')
    expect(byTestId('vm-not-responding').text()).toContain('Das System ist nicht hochgefahren')
    expect(exists('not-responding-wakes')).toBe(false)
    expect(text('not-responding-hint')).toContain('Starte die VM zuerst neu.')
    await useNuxtApp().$i18n.setLocale('en')
  })

  it('goes away when the VM answers again; a starting VM has no hint but the same actions', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/web', [STUCK])
    expect(exists('vm-not-responding')).toBe(true)
    es.emit('vm', { ...STUCK, state: 'starting' })
    await flushPromises()
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').attributes('data-state')).toBe('starting')
    expect(exists('vm-not-responding')).toBe(false)
    expect([exists('action-restart'), exists('action-reset'), exists('action-start')]).toEqual([true, true, false])
    es.emit('vm', { ...STUCK, state: 'running', responding: { guest_agent: null, orca: true, since: null } })
    await flushPromises()
    expect(exists('vm-not-responding')).toBe(false)
    expect(exists('action-pause')).toBe(true)
  })

  it('starts the VM again after a Reset by default', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/reset': OK({ vm: 'work', state: 'running' }) })
    await openApp('/vms/work/web', [STUCK])
    await click('action-reset')
    await submit('reset-dialog')
    expect(api.calls.find(c => c.path === '/vms/work/reset')!.body).toEqual({ start: true })
  })
})

describe('a VM paused by an Alert (#11)', () => {
  const PAUSED = '2026-11-19T10:15:00Z'
  const ALERTED = {
    ...WORK, state: 'paused', agents: null, reset_due: false,
    paused_by_alert: { time: PAUSED, domain: 'upload.exfil.example', signals: ['exfil', 'young'] },
  }
  const at = (iso: string) => {
    const d = new Date(iso)
    const sameDay = d.toDateString() === new Date().toDateString()
    return new Intl.DateTimeFormat('en', sameDay ? { timeStyle: 'short' } : { dateStyle: 'medium', timeStyle: 'short' }).format(d)
  }

  it('says which destination paused it, with its Signals and when, and offers Start', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/web', [ALERTED])
    const state = byTestId('page-bar-info').find('[data-testid="vm-state"]')
    expect(state.text()).toBe('Paused by Alert')
    expect(state.attributes('data-state')).toBe('paused')
    expect(state.attributes('data-by-alert')).toBe('true')
    expect(byTestId('vm-paused-by-alert').attributes('data-domain')).toBe('upload.exfil.example')
    expect(text('paused-by-alert-what')).toContain('upload.exfil.example')
    expect(text('paused-by-alert-what')).toContain(at(PAUSED))
    expect(text('paused-by-alert-hint')).toContain('The destination stays blocked.')
    expect(exists('action-start')).toBe(true)
  })

  it('in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/vms/work/web', [ALERTED])
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').text()).toBe('Wegen Verdacht pausiert')
    expect(text('paused-by-alert-what')).toContain('Die VM wollte upload.exfil.example')
    await useNuxtApp().$i18n.setLocale('en')
  })

  it('is an ordinary Pause without the mark, and goes away once the VM runs again', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/web', [{ ...ALERTED, paused_by_alert: null }])
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').text()).toBe('Paused')
    expect(exists('vm-paused-by-alert')).toBe(false)
    es.emit('vm', ALERTED)
    await flushPromises()
    expect(exists('vm-paused-by-alert')).toBe(true)
    es.emit('vm', { ...ALERTED, state: 'running' })
    await flushPromises()
    expect(exists('vm-paused-by-alert')).toBe(false)
    expect(byTestId('page-bar-info').find('[data-testid="vm-state"]').text()).toBe('Running')
  })
})

describe('lifecycle actions', () => {
  it('pauses with the CSRF header; the state comes from the stream', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/pause': OK({ vm: 'work', state: 'paused' }) })
    const { es } = await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await click('action-pause')
    const call = api.calls.find(c => c.path === '/vms/work/pause')!
    expect(call.method).toBe('POST')
    expect(call.headers['x-agentbox']).toBe('1')
    // still running until the Host says otherwise
    expect(exists('action-pause')).toBe(true)
    es.emit('vm', { ...WORK, state: 'paused', reset_due: false })
    await flushPromises()
    expect(exists('action-pause')).toBe(false)
  })

  it('starts a stopped VM', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/start': OK({ vm: 'work', state: 'running' }) })
    await openApp('/vms/work/web', [{ ...WORK, state: 'stopped', reset_due: false }])
    await click('action-start')
    expect(api.calls.filter(c => c.method === 'POST').map(c => c.path)).toEqual(['/vms/work/start'])
  })

  it('asks before a Reset, says what Build it brings, and can leave the VM off', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/reset': OK({ vm: 'work', state: 'shut off' }) })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await click('action-reset')
    expect(api.calls.some(c => c.path === '/vms/work/reset')).toBe(false)
    expect(text('reset-changes')).toBe('This Reset brings Build 20261102-1200 of Image base (now 20261020).')
    expect(text('reset-agents')).toBe('One agent is working right now.')
    await click('reset-start')        // untick "start after the Reset"
    await submit('reset-dialog')
    const call = api.calls.find(c => c.path === '/vms/work/reset')!
    expect(call.body).toEqual({ start: false })
    expect(exists('reset-dialog')).toBe(false)
  })

  it('shows a refused Reset in its dialog, translated', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'POST /vms/work/reset': { status: 409, body: { error: { code: 'image_has_no_build', message: 'x', detail: 'deutsch' } } },
    })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await click('action-reset')
    await submit('reset-dialog')
    expect(text('failure-text')).toMatch(/^The Image has no Build yet\./)
    expect(text('fault-message')).toBe('image_has_no_build: x')        // Details: the code and message
    expect(document.body.textContent).not.toContain('deutsch')          // never the detail
    expect(exists('reset-dialog')).toBe(true)
  })

  it('asks before a Restart', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/restart': OK() })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await click('action-restart')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
    await click('confirm-cancel')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
    await click('action-restart')
    await submit('restart-dialog')
    expect(api.calls.filter(c => c.path === '/vms/work/restart')).toHaveLength(1)
  })

  it('focuses a VM, and offers Focus off while others are paused', async () => {
    const api = fakeApi({
      'GET /session': SIGNED_IN,
      'POST /vms/work/focus': OK({ focus: 'work', others: [{ vm: 'priv', state: 'paused' }] }),
      'DELETE /focus': OK({ focus: 'off', others: [] }),
    })
    const { es } = await openApp('/vms/work/web', [{ ...WORK, reset_due: false }, vm('priv', 'running', { network: 2 })])
    expect(exists('action-focus-off')).toBe(false)
    await click('action-focus')
    expect(api.calls.find(c => c.path === '/vms/work/focus')?.method).toBe('POST')
    expect(document.body.textContent).toContain('Paused: priv')
    es.emit('vm', vm('priv', 'paused', { network: 2 }))
    await flushPromises()
    await click('action-focus-off')
    const off = api.calls.find(c => c.path === '/focus')!
    expect([off.method, off.headers['x-agentbox']]).toEqual(['DELETE', '1'])
  })
})

describe('Image and Build pin', () => {
  const IMAGES = OK({ images: [
    { name: 'base', base: true, current: '20261102-1200', builds: [
      { build: '20261102-1200', status: 'ok', file: 'base-20261102-1200.qcow2', current: true, agents: { claude: '2.1.0' } },
      { build: '20261101-1200', status: 'failed', file: null },
      { build: '20261020', status: 'ok', file: 'base-20261020.qcow2' }] },
    { name: 'rust', current: '20261101-0900', builds: [{ build: '20261101-0900', status: 'ok', file: 'rust-20261101-0900.qcow2' }] },
    { name: 'cuda', current: null, builds: [] },
  ] })

  it('pins the VM to an earlier Build, applied at the next Reset', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': IMAGES, 'PUT /vms/work/image': OK({ vm: 'work', image: 'base', build: '20261020' }) })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('image-change')
    const dialog = byTestId('image-dialog')
    // Images without a Build cannot be chosen; failed Builds cannot be pinned
    expect(dialog.findAll('[data-testid="image-choice"] [role="radio"]').map(r => r.attributes('value'))).toEqual(['base', 'rust'])
    expect(dialog.findAll('[data-testid="build-choice"] [role="radio"]').map(r => r.attributes('value')))
      .toEqual(['__current__', '20261102-1200', '20261020'])
    expect(dialog.text()).toContain('Applies at the next Reset')
    expect(byTestId('image-save').attributes('disabled')).toBeDefined()     // nothing changed yet
    await dialog.find('[role="radio"][value="20261020"]').trigger('click')
    await flushPromises()
    await submit('image-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/image')
    expect(put.body).toEqual({ image: 'base', build: '20261020' })
  })

  it('moves to another Image at its current Build', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': IMAGES, 'PUT /vms/work/image': OK() })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false, build_pin: '20261020' }])
    await click('image-change')
    await byTestId('image-dialog').find('[role="radio"][value="rust"]').trigger('click')
    await flushPromises()
    expect(byTestId('build-choice').find('[role="radio"][value="__current__"]').attributes('aria-checked')).toBe('true')
    await submit('image-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ image: 'rust', build: null })
  })
})

describe('tool versions in the VM (#104)', () => {
  const AVAILABLE = {
    checked: '2026-11-08T04:00:00Z', package_min_age_days: 2, orca_version: null,
    tools: { 'orca': '1.4.245', 'claude-code': '2.1.7', 'codex': '0.80.0', 'opencode': '1.2.3', 'playwright': '1.65.1', 'fedora': null },
  }
  const IMAGES = OK({ available: AVAILABLE, images: [{ name: 'base', base: true, current: '20261102-1200', package_updates: 3, builds: [
    { build: '20261102-1200', status: 'ok', current: true, updates: ['orca', 'claude-code'],
      tools: { 'orca': '1.4.241', 'claude-code': '2.1.5', 'codex': '0.80.0', 'opencode': '1.2.3', 'fedora': '44' } },
    { build: '20261020', status: 'ok', updates: ['orca', 'claude-code', 'opencode'],
      tools: { 'orca': '1.4.230', 'claude-code': '2.0.9', 'codex': null, 'opencode': '1.2.0', 'playwright': '1.65.1', 'fedora': '44' } },
  ] }] })
  const rows = () => [...byTestId('overview-versions').element.querySelectorAll('[data-testid="tool-row"]')]

  it('shows the versions of the Build its System disk came from next to what is available', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': IMAGES })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    const versions = byTestId('overview-versions')
    expect(versions.text()).toContain('In this VM')
    expect(rows().map(r => r.querySelector('[data-testid="tool-installed"]')!.textContent!.trim()))
      .toEqual(['1.4.230', '2.0.9', 'unknown', '1.2.0', '1.65.1', '44'])
    expect(rows().map(r => r.getAttribute('data-update'))).toEqual(['true', 'true', 'false', 'true', 'false', 'false'])
    expect(rows()[1]!.querySelector('[data-testid="tool-available"]')!.textContent).toContain('2.1.7')
    // package updates are counted for the Image's current Build, which this VM does not run yet
    expect(versions.find('[data-testid="tool-packages"]').exists()).toBe(false)
    expect(text('overview-versions-hint')).toBe('A new Build of Image base brings them at the VM\'s next Reset after it.')
  })

  it('counts the package updates of the current Build the VM runs', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': IMAGES })
    const disk = { since: '2026-11-02T13:00:00Z', age_days: 1, file: 'base-20261102-1200.qcow2', image: 'base', build: '20261102-1200' }
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false, reset_changes_build: false, system_disk: disk }])
    expect(byTestId('overview-versions').find('[data-testid="tool-packages"]').text()).toContain('3 updates available')
  })

  it('shows unknown when the Images cannot be read', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    expect(rows().map(r => r.querySelector('[data-testid="tool-installed"]')!.textContent!.trim())).toEqual(Array(6).fill('unknown'))
    expect(exists('overview-versions-hint')).toBe(false)
  })
})

describe('memory limit', () => {
  const SET = (applies: string | null) => OK({ vm: 'work', memory_mib: 32768, previous_mib: 26624, changed: applies !== null,
    state: applies === 'next_start' ? 'shut off' : 'running', applies, message: 'deutsch' })

  it('changes the limit of a running VM for its next Restart, which can follow right away', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/memory': SET('next_restart'), 'POST /vms/work/restart': OK({ vm: 'work', state: 'running' }) })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('memory-change')
    expect(text('memory-current')).toContain('26624 MiB (= 26 GiB)')
    expect(text('memory-applies')).toBe('Applies at the next Restart or Reset. Until then the running VM keeps its memory.')
    expect(byTestId('memory-save').attributes('disabled')).toBeDefined()     // nothing changed yet
    await type('memory-input', '512')
    expect(byTestId('memory-dialog').text()).toContain('A whole number of MiB, at least 1024.')
    expect(byTestId('memory-save').attributes('disabled')).toBeDefined()
    await type('memory-input', '32768')
    expect(byTestId('memory-dialog').text()).toContain('= 32 GiB')
    await submit('memory-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/memory')
    expect(put.headers['x-agentbox']).toBe('1')
    expect(put.body).toEqual({ memory_mib: 32768 })
    expect(text('memory-saved-text')).toBe('Memory limit of work: 32 GiB. It applies at the next Restart.')
    expect(text('memory-agents')).toBe('One agent is working right now.')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
    await click('memory-restart')
    expect(api.calls.filter(c => c.path === '/vms/work/restart').map(c => [c.method, c.headers['x-agentbox']])).toEqual([['POST', '1']])
    expect(exists('memory-saved')).toBe(false)
  })

  it('can leave the Restart for later', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/memory': SET('next_restart') })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('memory-change')
    await type('memory-input', '32768')
    await submit('memory-dialog')
    await click('memory-later')
    expect(exists('memory-saved')).toBe(false)
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
  })

  it('applies to a stopped VM at its next start, without a Restart', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/memory': SET('next_start') })
    await openApp('/vms/work/config', [{ ...WORK, state: 'stopped', reset_due: false }])
    await click('memory-change')
    expect(text('memory-applies')).toBe('Applies when the VM starts next.')
    await type('memory-input', '32768')
    await submit('memory-dialog')
    expect(exists('memory-dialog')).toBe(false)
    expect(exists('memory-saved')).toBe(false)
    expect(document.body.textContent).toContain('Memory limit of work: 32 GiB')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
  })

  it('is not changed while the VM is paused', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/memory': SET('next_restart') })
    await openApp('/vms/work/config', [{ ...WORK, state: 'paused', reset_due: false }])
    await click('memory-change')
    expect(text('memory-paused')).toContain('Wake it first, then change the limit.')
    expect(exists('memory-applies')).toBe(false)
    await type('memory-input', '16384')
    expect(byTestId('memory-save').attributes('disabled')).toBeDefined()
    await submit('memory-dialog')
    expect(api.calls.some(c => c.method === 'PUT')).toBe(false)
  })

  it('shows agentbox\'s refusal translated and stays open', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'PUT /vms/work/memory': { status: 400, body: { error: { code: 'invalid_memory', message: 'x', field: 'memory_mib', detail: 'Speichergrenze' } } },
    })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('memory-change')
    await type('memory-input', '999999')
    await submit('memory-dialog')
    expect(byTestId('memory-error').find('[data-testid="failure-text"] p').text()).toBe('The memory limit must be at least 1024 MiB and at most the Host\'s memory.')
    expect(exists('memory-dialog')).toBe(true)
  })
})

describe('Container image cleanup', () => {
  const SET = (enabled: boolean, days: number) => OK({ vm: 'work', container_image_cleanup: enabled, container_image_cleanup_days: days,
    previous: { container_image_cleanup: true, container_image_cleanup_days: 7 }, changed: true, message: 'deutsch' })
  const shown = () => text('overview-container-image-cleanup')
  const flip = async () => { await byTestId('container-image-cleanup-dialog').find('[role="switch"]').trigger('click'); await flushPromises() }
  const isOn = () => byTestId('container-image-cleanup-dialog').find('[role="switch"]').attributes('aria-checked')

  it('shows after N days or off, and on / 7 days when the VM object has no keys', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    expect(shown()).toBe('Container image cleanup: after 7 days')
    es.emit('vm', { ...WORK, reset_due: false, container_image_cleanup: true, container_image_cleanup_days: 14 })
    await flushPromises()
    expect(shown()).toBe('Container image cleanup: after 14 days')
    es.emit('vm', { ...WORK, reset_due: false, container_image_cleanup: false, container_image_cleanup_days: 14 })
    await flushPromises()
    expect(shown()).toBe('Container image cleanup: off')
  })

  it('shows the value in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false, container_image_cleanup: false }])
    await useNuxtApp().$i18n.setLocale('de')
    await flushPromises()
    expect(shown()).toBe('Container-Images aufräumen: aus')
  })

  it('changes the days alone, checks them first, and sends only what changed', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/container-image-cleanup': SET(true, 14) })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('container-image-cleanup-change')
    expect(isOn()).toBe('true')
    expect((byTestId('container-image-cleanup-days').element as HTMLInputElement).value).toBe('7')
    expect(byTestId('container-image-cleanup-save').attributes('disabled')).toBeDefined()    // nothing changed yet
    for (const bad of ['0', '366', 'x', '']) {
      await type('container-image-cleanup-days', bad)
      expect(text('container-image-cleanup-dialog')).toContain('A whole number of days from 1 to 365.')
      expect(byTestId('container-image-cleanup-save').attributes('disabled')).toBeDefined()
    }
    await type('container-image-cleanup-days', '14')
    await submit('container-image-cleanup-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/container-image-cleanup')
    expect(put.headers['x-agentbox']).toBe('1')
    expect(put.body).toEqual({ days: 14 })
    expect(exists('container-image-cleanup-dialog')).toBe(false)
    expect(document.body.textContent).toContain('Container image cleanup of work saved')
  })

  it('turns it off and keeps the days, which come back when it is turned on', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/container-image-cleanup': SET(false, 14) })
    const { es } = await openApp('/vms/work/config', [{ ...WORK, reset_due: false, container_image_cleanup_days: 14 }])
    await click('container-image-cleanup-change')
    await flip()
    expect(isOn()).toBe('false')
    await submit('container-image-cleanup-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ enabled: false })
    es.emit('vm', { ...WORK, reset_due: false, container_image_cleanup: false, container_image_cleanup_days: 14 })
    await flushPromises()
    await click('container-image-cleanup-change')
    expect(isOn()).toBe('false')
    expect((byTestId('container-image-cleanup-days').element as HTMLInputElement).value).toBe('14')
  })

  it('sends both values when both changed', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/container-image-cleanup': SET(false, 30) })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('container-image-cleanup-change')
    await flip()
    await type('container-image-cleanup-days', '30')
    await submit('container-image-cleanup-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ enabled: false, days: 30 })
  })

  it('shows the refusal by its code and stays open', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'PUT /vms/work/container-image-cleanup': { status: 400, body: { error: { code: 'invalid_cleanup_days', message: 'x', field: 'days', detail: 'Tage' } } },
    })
    await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    await click('container-image-cleanup-change')
    await type('container-image-cleanup-days', '30')
    await submit('container-image-cleanup-dialog')
    expect(text('failure-text')).toMatch(/^The days for the Container image cleanup must be a whole number from 1 to 365\./)
    expect(text('fault-message')).toBe('invalid_cleanup_days: x')
    expect(text('container-image-cleanup-error')).not.toContain('Tage')
    expect(exists('container-image-cleanup-dialog')).toBe(true)
  })
})

describe('hold time (#39)', () => {
  const SET = (seconds: number | null, previous: number | null) => OK({ vm: 'work', hold_seconds: seconds, previous, changed: true, message: 'deutsch' })
  const shown = () => text('overview-hold-time').replace(/\s+/g, ' ')
  const flip = async () => { await byTestId('hold-time-dialog').find('[role="switch"]').trigger('click'); await flushPromises() }
  const isOn = () => byTestId('hold-time-dialog').find('[role="switch"]').attributes('aria-checked')
  const BY_SETTING = { ...WORK, reset_due: false, hold_seconds: null, hold_seconds_effective: 30 }
  const OWN = { ...WORK, reset_due: false, hold_seconds: 10, hold_seconds_effective: 10 }

  it('shows the Setting\'s or the VM\'s own, follows vm events, and in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/config', [BY_SETTING])
    expect(shown()).toBe('Hold for an entry: 30 s (from the Settings)')
    es.emit('vm', OWN)
    await flushPromises()
    expect(shown()).toBe('Hold for an entry: 10 s (this VM\'s own)')
    es.emit('vm', { ...OWN, hold_seconds: 0, hold_seconds_effective: 0 })
    await flushPromises()
    expect(shown()).toBe('Hold for an entry: none, refused at once (this VM\'s own)')
    await useNuxtApp().$i18n.setLocale('de')
    await flushPromises()
    expect(shown()).toBe('Auf einen Eintrag warten: nicht, sofort abgelehnt (eigener Wert der VM)')
    es.emit('vm', { ...WORK, reset_due: false })      // a backend that does not say
    await flushPromises()
    expect(shown()).toBe('Auf einen Eintrag warten: —')
  })

  it('gives the VM its own, checks the range first and sends the seconds', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/hold-time': SET(10, null) })
    await openApp('/vms/work/config', [BY_SETTING])
    await click('hold-time-change')
    expect(isOn()).toBe('false')
    expect(text('hold-time-setting')).toBe('The Setting “Hold for an entry” applies: 30 s.')
    expect(byTestId('hold-time-save').attributes('disabled')).toBeDefined()    // nothing changed yet
    await flip()
    expect((byTestId('hold-time-seconds').element as HTMLInputElement).value).toBe('30')
    for (const bad of ['121', '-1', 'x', '1.5', '']) {
      await type('hold-time-seconds', bad)
      expect(text('hold-time-dialog')).toContain('A whole number of seconds from 0 to 120.')
      expect(byTestId('hold-time-save').attributes('disabled')).toBeDefined()
    }
    await type('hold-time-seconds', '10')
    await submit('hold-time-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/hold-time')
    expect(put.headers['x-agentbox']).toBe('1')
    expect(put.body).toEqual({ seconds: 10 })
    expect(exists('hold-time-dialog')).toBe(false)
    expect(document.body.textContent).toContain('Hold time of work saved')
  })

  it('takes 0, which refuses at once', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/hold-time': SET(0, 10) })
    await openApp('/vms/work/config', [OWN])
    await click('hold-time-change')
    expect(isOn()).toBe('true')
    expect((byTestId('hold-time-seconds').element as HTMLInputElement).value).toBe('10')
    expect(byTestId('hold-time-save').attributes('disabled')).toBeDefined()    // its own value again
    await type('hold-time-seconds', '0')
    await submit('hold-time-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ seconds: 0 })
  })

  it('removes the VM\'s own, so the Setting applies', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'DELETE /vms/work/hold-time': SET(null, 10) })
    await openApp('/vms/work/config', [OWN])
    await click('hold-time-change')
    await flip()
    expect(text('hold-time-setting')).toBe('The Setting “Hold for an entry” applies.')
    await submit('hold-time-dialog')
    const call = api.calls.find(c => c.method === 'DELETE')!
    expect(call.path).toBe('/vms/work/hold-time')
    expect(call.headers['x-agentbox']).toBe('1')
    expect(api.calls.some(c => c.method === 'PUT')).toBe(false)
    expect(exists('hold-time-dialog')).toBe(false)
  })

  it('shows the refusal by its code and stays open', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'PUT /vms/work/hold-time': { status: 400, body: { error: { code: 'invalid_hold_seconds', message: 'x', field: 'seconds', detail: 'Sekunden' } } },
    })
    await openApp('/vms/work/config', [BY_SETTING])
    await click('hold-time-change')
    await flip()
    await type('hold-time-seconds', '20')
    await submit('hold-time-dialog')
    expect(text('failure-text')).toMatch(/^The hold time must be a whole number of seconds from 0 to 120\./)
    expect(text('fault-message')).toBe('invalid_hold_seconds: x')
    expect(exists('hold-time-dialog')).toBe(true)
  })
})

describe('VM variables', () => {
  const SET = (env: Record<string, string>, applies: string | null) => OK({ vm: 'work', env, changed: applies !== null,
    state: applies === 'next_start' ? 'shut off' : 'running', applies, message: 'deutsch' })
  const WITH = { ...WORK, reset_due: false, env: { DATABASE_URL: 'postgres://db/x', NODE_ENV: 'development' } }

  it('lists them in the overview, none when there are none', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/config', [WITH])
    expect(text('overview-env-list')).toContain('DATABASE_URL')
    expect(text('overview-env-list')).toContain('postgres://db/x')
    es.emit('vm', { ...WITH, env: {} })
    await flushPromises()
    expect(text('overview-env-none')).toContain('None.')
  })

  it('marks a variable the record keeps but agentbox no longer passes on, in the overview and the dialog', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/config', [WITH])
    expect(exists('overview-env-refused-NODE_ENV')).toBe(false)
    es.emit('vm', { ...WITH, env_refused: ['NODE_ENV'] })
    await flushPromises()
    expect(text('overview-env-refused-NODE_ENV')).toBe('not passed on: the name is reserved')
    expect(exists('overview-env-refused-DATABASE_URL')).toBe(false)
    await click('env-change')
    expect(exists('env-refused-0')).toBe(false)
    expect(text('env-refused-1')).toBe('Not passed on: the name is reserved. Delete this variable before saving.')
  })

  it('saves the whole table for the next Restart, which can follow right away', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/env': SET({ NODE_ENV: 'test', FLAG: 'a "b" $c' }, 'next_restart'),
      'POST /vms/work/restart': OK({ vm: 'work', state: 'running' }) })
    await openApp('/vms/work/config', [WITH])
    await click('env-change')
    expect(text('env-applies')).toBe('Applies at the next Restart or Reset. Until then the VM keeps the VM variables it started with.')
    expect(byTestId('env-save').attributes('disabled')).toBeDefined()     // nothing changed yet
    await click('env-remove-0')
    await type('env-value-0', 'test')
    await click('env-add')
    await type('env-name-1', 'FLAG')
    await type('env-value-1', 'a "b" $c')
    await submit('env-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/env')
    expect(put.headers['x-agentbox']).toBe('1')
    expect(put.body).toEqual({ env: { NODE_ENV: 'test', FLAG: 'a "b" $c' } })
    expect(text('env-saved-text')).toBe('VM variables of work saved. They apply at the next Restart.')
    expect(text('env-agents')).toBe('One agent is working right now.')
    await click('env-restart')
    expect(api.calls.filter(c => c.path === '/vms/work/restart').map(c => c.method)).toEqual(['POST'])
    expect(exists('env-saved')).toBe(false)
  })

  it('applies to a stopped VM at its next start; removing every row sends an empty list', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/env': SET({}, 'next_start') })
    await openApp('/vms/work/config', [{ ...WITH, state: 'stopped' }])
    await click('env-change')
    expect(text('env-applies')).toBe('Applies when the VM starts next.')
    await click('env-remove-1')
    await click('env-remove-0')
    await submit('env-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ env: {} })
    expect(exists('env-dialog')).toBe(false)
    expect(document.body.textContent).toContain('VM variables of work saved')
    expect(api.calls.some(c => c.path === '/vms/work/restart')).toBe(false)
  })

  it('says at the row what is wrong before sending', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [WITH])
    await click('env-change')
    await type('env-name-0', 'NODE-ENV')
    expect(text('env-problem-0')).toBe('A-Z, a-z, 0-9 and _, not starting with a digit, at most 64 characters.')
    await type('env-name-0', 'NODE_ENV')
    expect(text('env-problem-1')).toBe('This name is given twice.')
    expect(byTestId('env-save').attributes('disabled')).toBeDefined()
    await submit('env-dialog')
    expect(api.calls.some(c => c.method === 'PUT')).toBe(false)
  })

  it('says when the list is too much for the Control Room and points to agentbox set-env', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [WITH])
    await click('env-change')
    await type('env-value-0', 'x'.repeat(4000))
    await type('env-value-1', 'x'.repeat(4000))
    expect(exists('env-too-big')).toBe(false)
    await click('env-add')
    await type('env-name-2', 'MORE')
    await type('env-value-2', 'x'.repeat(4000))
    expect(text('env-too-big')).toBe('Too much for the Control Room, which takes at most 8 KiB at once. Set long or many '
      + 'variables on the Host with agentbox set-env work NAME=VALUE ...')
    expect(byTestId('env-save').attributes('disabled')).toBeDefined()
    await submit('env-dialog')
    expect(api.calls.some(c => c.method === 'PUT')).toBe(false)
  })

  it('names the variable agentbox refuses and stays open', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'PUT /vms/work/env': { status: 400, body: { error: { code: 'env_name_reserved', message: 'x', field: 'env', params: { name: 'NODE_OPTIONS' } } } },
    })
    await openApp('/vms/work/config', [WITH])
    await click('env-change')
    await click('env-add')
    await type('env-name-2', 'NODE_OPTIONS')
    await submit('env-dialog')
    expect(byTestId('env-error').find('[data-testid="failure-text"] p').text()).toBe('NODE_OPTIONS: a Safeguard or Agent Box itself sets or reads this variable, it cannot be a VM variable.')
    expect(exists('env-dialog')).toBe(true)
  })
})

describe('VM secrets', () => {
  const VALUE = 'hunter2-Geheim'
  const CHANGED = (secrets: string[], applies: string | null) => OK({ vm: 'work', secrets, changed: applies !== null,
    state: applies === 'next_start' ? 'shut off' : 'running', applies, message: 'deutsch' })
  const WITH = { ...WORK, reset_due: false, env: { NODE_ENV: 'development' }, secrets: ['API_KEY', 'DB_PASSWORD'] }

  it('lists the names with •••• and never a value, none when there are none', async () => {
    fakeApi({ 'GET /session': SIGNED_IN })
    const { es } = await openApp('/vms/work/config', [WITH])
    expect(text('overview-secret-API_KEY')).toContain('API_KEY')
    expect(text('overview-secret-API_KEY')).toContain('••••')
    expect(text('overview-secret-DB_PASSWORD')).toContain('••••')
    expect(exists('overview-secret-refused-API_KEY')).toBe(false)
    es.emit('vm', { ...WITH, secrets_refused: ['API_KEY'] })
    await flushPromises()
    expect(text('overview-secret-refused-API_KEY')).toBe('not passed on: the name is reserved')
    es.emit('vm', { ...WITH, secrets: [] })
    await flushPromises()
    expect(text('overview-secrets-none')).toContain('None.')
  })

  it('adds one: the value goes in the body of a PUT once, and the form forgets it', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/secrets/TOKEN': CHANGED(['API_KEY', 'DB_PASSWORD', 'TOKEN'], 'next_restart'),
      'POST /vms/work/restart': OK({ vm: 'work', state: 'running' }) })
    await openApp('/vms/work/config', [WITH])
    await click('secret-add')
    expect(text('secret-applies')).toBe('Applies at the next Restart or Reset. Until then the VM keeps the secrets it started with.')
    expect(byTestId('secret-value').attributes('type')).toBe('password')
    expect(byTestId('secret-send').attributes('disabled')).toBeDefined()     // no name yet
    await type('secret-name', 'TOKEN')
    await type('secret-value', VALUE)
    await submit('secret-dialog')
    const put = api.calls.find(c => c.method === 'PUT')!
    expect(put.path).toBe('/vms/work/secrets/TOKEN')
    expect(put.headers['x-agentbox']).toBe('1')
    expect(put.body).toEqual({ value: VALUE })
    expect(text('secret-saved-text')).toBe('Secrets of work changed. They apply at the next Restart.')
    expect(document.body.innerHTML).not.toContain(VALUE)
    await click('secret-restart')
    expect(api.calls.filter(c => c.path === '/vms/work/restart').map(c => c.method)).toEqual(['POST'])
    expect(exists('secret-saved')).toBe(false)
  })

  it('replaces the value of one without asking for its name, and never shows the old one', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/secrets/API_KEY': CHANGED(['API_KEY', 'DB_PASSWORD'], 'next_start') })
    await openApp('/vms/work/config', [{ ...WITH, state: 'stopped' }])
    await click('secret-replace-API_KEY')
    expect(exists('secret-name')).toBe(false)
    expect((byTestId('secret-value').element as HTMLInputElement).value).toBe('')
    expect(text('secret-applies')).toBe('Applies when the VM starts next.')
    await type('secret-value', VALUE)
    await submit('secret-dialog')
    expect(api.calls.find(c => c.method === 'PUT')!.body).toEqual({ value: VALUE })
    expect(exists('secret-dialog')).toBe(false)
    expect(document.body.textContent).toContain('Secret API_KEY of work saved')
    expect(document.body.innerHTML).not.toContain(VALUE)
  })

  it('removes one with DELETE after asking', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'DELETE /vms/work/secrets/DB_PASSWORD': CHANGED(['API_KEY'], 'next_start') })
    await openApp('/vms/work/config', [{ ...WITH, state: 'stopped' }])
    await click('secret-remove-DB_PASSWORD')
    expect(text('secret-remove-text')).toContain('Its value is gone for good.')
    expect(exists('secret-value')).toBe(false)
    expect(api.calls.some(c => c.method === 'DELETE')).toBe(false)
    await submit('secret-dialog')
    expect(api.calls.filter(c => c.method === 'DELETE').map(c => c.path)).toEqual(['/vms/work/secrets/DB_PASSWORD'])
    expect(exists('secret-dialog')).toBe(false)
    expect(document.body.textContent).toContain('Secret DB_PASSWORD of work removed')
  })

  it('says what is wrong before sending: the form of the name, a VM variable or a secret of that name, a control character', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN })
    await openApp('/vms/work/config', [WITH])
    await click('secret-add')
    await type('secret-name', 'API-KEY')
    expect(text('secret-problem')).toBe('A-Z, a-z, 0-9 and _, not starting with a digit, at most 64 characters.')
    await type('secret-name', 'NODE_ENV')
    expect(text('secret-problem')).toBe('This name is a VM variable of the VM. A name cannot be both.')
    await type('secret-name', 'API_KEY')
    expect(text('secret-problem')).toBe('The VM has a secret of this name already. Replace it in the list.')
    await type('secret-name', 'NEW_KEY')
    await type('secret-value', 'a\u0007b')
    expect(text('secret-problem')).toBe('No line breaks or other control characters.')
    expect(byTestId('secret-send').attributes('disabled')).toBeDefined()
    await submit('secret-dialog')
    expect(api.calls.some(c => c.method === 'PUT')).toBe(false)
  })

  it('names the secret agentbox refuses and stays open', async () => {
    fakeApi({
      'GET /session': SIGNED_IN,
      'PUT /vms/work/secrets/NODE_OPTIONS': { status: 400, body: { error: { code: 'secret_name_reserved', message: 'x', field: 'name', params: { name: 'NODE_OPTIONS' } } } },
    })
    await openApp('/vms/work/config', [WITH])
    await click('secret-add')
    await type('secret-name', 'NODE_OPTIONS')
    await type('secret-value', VALUE)
    await submit('secret-dialog')
    expect(byTestId('secret-error').find('[data-testid="failure-text"] p').text()).toBe('NODE_OPTIONS: a Safeguard or Agent Box itself sets or reads this variable, it cannot be a secret.')
    expect(exists('secret-dialog')).toBe(true)
  })
})

describe('deleting a VM', () => {
  it('needs the typed name, archives the Data disk by default, and goes back to the list', async () => {
    const api = fakeApi({
      'GET /session': SIGNED_IN,
      'DELETE /vms/work': OK({ vm: 'work', data_disk: 'archived', archive: '/var/lib/agentbox/archive/work-data-x.qcow2', resumed: false }),
    })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await openMenu()
    await click('action-delete')
    expect(byTestId('confirm-ok', byTestId('delete-dialog').element).attributes('disabled')).toBeDefined()
    await type('confirm-typed', 'wor')
    await submit('delete-dialog')
    expect(api.calls.some(c => c.method === 'DELETE')).toBe(false)
    await type('confirm-typed', 'work')
    expect(byTestId('confirm-ok', byTestId('delete-dialog').element).attributes('disabled')).toBeUndefined()
    await submit('delete-dialog')
    const del = api.calls.find(c => c.method === 'DELETE')!
    expect(del.path).toBe('/vms/work')
    expect(del.body).toEqual({ confirm: 'work', delete_data_disk: false })
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/vms'))
    expect(document.body.textContent).toContain('Data disk archived on the Host: /var/lib/agentbox/archive/work-data-x.qcow2')
  })

  it('deletes the Data disk only when asked', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'DELETE /vms/work': OK({ vm: 'work', data_disk: 'deleted', archive: null }) })
    await openApp('/vms/work/web', [{ ...WORK, reset_due: false }])
    await openMenu()
    await click('action-delete')
    expect(byTestId('delete-dialog').text()).toContain('the Data disk (repositories, Orca data, agent transcripts) is archived')
    await click('delete-data-disk')
    expect(byTestId('delete-dialog').text()).toContain('deleted for good')
    await type('confirm-typed', 'work')
    await submit('delete-dialog')
    expect(api.calls.find(c => c.method === 'DELETE')!.body).toEqual({ confirm: 'work', delete_data_disk: true })
  })
})

describe('creating a VM', () => {
  const routes = (extra = {}) => ({
    'GET /session': SIGNED_IN,
    'GET /images': OK({ images: [
      { name: 'base', base: true, current: '20261102-1200', builds: [] },
      { name: 'rust', current: '20261101-0900', builds: [] },
      { name: 'cuda', current: null, builds: [] }] }),
    'GET /settings': OK({ settings: { default_image: { value: 'base' }, default_memory_mib: { value: 16384 }, default_data_disk_gib: { value: 200 } } }),
    ...extra,
  })

  it('keeps the CLI\'s name rules before anything is sent', async () => {
    const api = fakeApi(routes())
    await openApp('/vms', [WORK])
    await click('vm-create')
    const form = byTestId('create-dialog')
    expect(form.text()).toContain('Network and Orca port are assigned by the Host.')
    for (const [name, message] of [['Lab', 'Use 2 to 16 lowercase letters'], ['vms', 'This name is reserved.'],
      ['work', 'A VM of that name exists already.']] as const) {
      await type('create-name', name)
      expect(form.text()).toContain(message)
      expect(byTestId('create-submit').attributes('disabled')).toBeDefined()
    }
    await type('create-owners', 'likt0r bad/owner')
    expect(form.text()).toContain('Not a GitHub name: bad/owner')
    await type('create-name', 'lab')
    await type('create-memory', '512')
    expect(form.text()).toContain('at least 1024')
    await submit('create-dialog')
    expect(api.calls.some(c => c.method === 'POST')).toBe(false)
  })

  it('sends the VM with the Settings\' defaults filled in and opens it', async () => {
    const api = fakeApi(routes({ 'POST /vms': { status: 201, body: { vm: 'lab', network: 3, orca_port: 6803, image: 'base' } } }))
    const { es } = await openApp('/vms', [WORK])
    await click('vm-create')
    expect((byTestId('create-memory').element as HTMLInputElement).value).toBe('16384')
    expect(byTestId('create-dialog').text()).toContain('= 16 GiB')
    expect((byTestId('create-disk').element as HTMLInputElement).value).toBe('200')
    await type('create-name', 'lab')
    await type('create-owners', 'likt0r, acme')
    await submit('create-dialog')
    const post = api.calls.find(c => c.method === 'POST')!
    expect(post.path).toBe('/vms')
    expect(post.headers['x-agentbox']).toBe('1')
    expect(post.body).toEqual({ name: 'lab', image: 'base', memory_mib: 16384, data_disk_gib: 200,
      github_owners: ['likt0r', 'acme'], copy_allowlist_from: null, copy_ssh_keys_from: null })
    es.emit('state', { vms: [WORK, vm('lab', 'stopped', { network: 3 })], problems: [] })
    await flushPromises()
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/vms/lab/overview'))
    expect(document.body.textContent).toContain('Network 3, Orca port 6803.')
  })

  it('fills the Settings\' defaults again when opened again, from the copy already read', async () => {
    const api = fakeApi(routes())
    await openApp('/vms', [WORK])
    await click('vm-create')
    await type('create-memory', '20000')
    document.body.querySelectorAll<HTMLElement>('[data-testid="create-dialog"] button').forEach((b) => { if (b.textContent?.trim() === 'Cancel') b.click() })
    await flushPromises()
    await click('vm-create')
    expect((byTestId('create-memory').element as HTMLInputElement).value).toBe('16384')
    expect((byTestId('create-disk').element as HTMLInputElement).value).toBe('200')
    await type('create-name', 'lab')
    await submit('create-dialog')
    expect(api.calls.find(c => c.method === 'POST')?.body).toMatchObject({ image: 'base', memory_mib: 16384 })
    expect(api.calls.filter(c => c.path === '/settings')).toHaveLength(1)
  })

  it('goes on without the Settings\' defaults when they cannot be read, and takes them at the next opening', async () => {
    let failing = true
    const api = fakeApi(routes({ 'GET /settings': () => (failing
      ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } }
      : OK({ settings: { default_image: { value: 'rust' }, default_memory_mib: { value: 16384 }, default_data_disk_gib: { value: 200 } } })) }))
    await openApp('/vms', [WORK])
    await click('vm-create')
    expect((byTestId('create-memory').element as HTMLInputElement).value).toBe('')
    expect(byTestId('create-dialog').find('[data-read]').exists()).toBe(false)      // an extra: no failure shown
    document.body.querySelectorAll<HTMLElement>('[data-testid="create-dialog"] button').forEach((b) => { if (b.textContent?.trim() === 'Cancel') b.click() })
    await flushPromises()
    failing = false
    await click('vm-create')
    await flushPromises()
    expect((byTestId('create-memory').element as HTMLInputElement).value).toBe('16384')
    expect(api.calls.filter(c => c.path === '/settings')).toHaveLength(2)
  })

  it('a change of the Settings reaches the next opening', async () => {
    let memory = 16384
    fakeApi(routes({ 'GET /settings': () => OK({ settings: { default_image: { value: 'base' }, default_memory_mib: { value: memory }, default_data_disk_gib: { value: 200 } } }) }))
    const { es } = await openApp('/vms', [WORK])
    await click('vm-create')
    document.body.querySelectorAll<HTMLElement>('[data-testid="create-dialog"] button').forEach((b) => { if (b.textContent?.trim() === 'Cancel') b.click() })
    await flushPromises()
    memory = 32768
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: null, actor: 'root', kind: 'settings', action: 'set-settings', code: 'set-settings', outcome: 'ok', description: '' })
    await flushPromises()
    await click('vm-create')
    await flushPromises()
    expect((byTestId('create-memory').element as HTMLInputElement).value).toBe('32768')
  })

  it('reads the VM list after creating one, also before the stream tells it', async () => {
    const api = fakeApi(routes({
      'POST /vms': { status: 201, body: { vm: 'lab', network: 3, orca_port: 6803, image: 'base' } },
      'GET /vms': OK({ vms: [WORK, vm('lab', 'stopped', { network: 3 })], problems: [] }),
    }))
    await openApp('/vms', [WORK])
    await click('vm-create')
    await type('create-name', 'lab')
    await submit('create-dialog')
    await vi.waitFor(() => expect(api.calls.filter(c => c.method === 'GET' && c.path === '/vms')).toHaveLength(1))
    await vi.waitFor(() => expect(useRouter().currentRoute.value.path).toBe('/vms/lab/overview'))
    await vi.waitFor(() => expect(exists('vm-detail')).toBe(true))
  })

  it('copies the SSH keys of another VM once when asked, and says how many', async () => {
    const api = fakeApi(routes({ 'POST /vms': { status: 201, body: { vm: 'lab', network: 3, orca_port: 6803, image: 'base',
      ssh_keys_from: 'work', ssh_keys: [{ fingerprint: 'SHA256:a', name: 'laptop', type: 'ssh-ed25519' },
        { fingerprint: 'SHA256:b', name: 'phone', type: 'ssh-ed25519' }] } } }))
    await openApp('/vms', [WORK])
    await click('vm-create')
    expect(byTestId('create-dialog').text()).toContain('Copy SSH keys from')
    expect(byTestId('create-dialog').text()).toContain('SSH access stays off until you turn it on.')
    await type('create-name', 'lab')
    // the select's hidden form control takes a value the way autofill gives it: an input event
    const native = (document.body.querySelector<HTMLSelectElement>('select[name="copy_ssh_keys_from"]')
      ?? document.body.querySelectorAll<HTMLSelectElement>('[data-testid="create-dialog"] select')[2])!
    if (![...native.options].some(o => o.value === 'work')) native.insertAdjacentHTML('beforeend', '<option value="work">work</option>')
    native.value = 'work'
    native.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    expect(text('create-copy-ssh')).toContain('work')
    await submit('create-dialog')
    const post = api.calls.find(c => c.method === 'POST')!
    expect(post.body).toMatchObject({ name: 'lab', copy_allowlist_from: null, copy_ssh_keys_from: 'work' })
    await vi.waitFor(() => expect(document.body.textContent).toContain('Network 3, Orca port 6803. 2 SSH keys copied from work.'))
  })

  it('shows agentbox\'s refusal translated', async () => {
    fakeApi(routes({ 'POST /vms': { status: 409, body: { error: { code: 'vm_leftovers', message: 'x', detail: 'Reste' } } } }))
    await openApp('/vms', [WORK])
    await click('vm-create')
    await type('create-name', 'lab')
    await submit('create-dialog')
    expect(text('failure-text')).toMatch(/^An earlier VM of that name left something behind\./)
    expect(text('fault-message')).toBe('vm_leftovers: x')
    expect(byTestId('create-error').text()).not.toContain('Reste')
    expect(exists('create-dialog')).toBe(true)
  })
})

describe('tool versions follow the Activity', () => {
  const entry = (action: string, kind = 'action') => ({ time: '2026-11-03T12:00:00Z', vm: null, actor: 'timer', kind, action, code: action, outcome: 'ok', description: '' })
  const wait = (check: () => void) => vi.waitFor(check, { timeout: 3000, interval: 20 })

  async function open() {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK({ images: [] }) })
    const opened = await openApp('/vms/work/config', [{ ...WORK, reset_due: false }])
    return { ...opened, loads: () => api.calls.filter(c => c.path === '/images').length }
  }

  it.each(['maintenance.versions', 'update-now'])('%s reads the Images again', async (code) => {
    const { es, loads } = await open()
    expect(loads()).toBe(1)
    es.emit('activity', entry(code))
    await wait(() => expect(loads()).toBe(2))
  })

  it('a Build\'s end reads the Images again, once with its build.ok entry', async () => {
    const { es, loads } = await open()
    es.emit('build', { image: 'base', build: '20261103-1200', status: 'ok', step: 'done', started: 't', finished: 't', error: null, problems: [], actor: 'timer', unit: 'u' })
    await wait(() => expect(loads()).toBe(2))
    es.emit('activity', entry('build.ok', 'build'))
    await flushPromises()
    expect(loads()).toBe(2)
  })

  it('ignores other codes and a hello that resumed; a hello that could not resume reads again', async () => {
    const { es, loads } = await open()
    es.emit('activity', entry('start'))
    es.emit('activity', entry('build.failed', 'build'))
    es.emit('hello', { stream: 'x', resumed: true })
    await new Promise(r => setTimeout(r, 500))
    expect(loads()).toBe(1)
    es.emit('hello', { stream: 'y', resumed: false })
    await wait(() => expect(loads()).toBe(2))
  })
})
