// The Watchlist view against a fake backend: Alerts across VMs (new first, mark as seen,
// live), checking a domain (Signals and why), Harmless marks (add, remove after asking),
// the hand-maintained Watchlist and the Legitimate domains (add, note, remove; what only
// the Host may do) and the Feeds' state.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { resetSessionForTests } from '~/composables/useSession'
import { resetLiveForTests } from '~/composables/useLive'
import { FakeEventSource } from './fakes'
import { $, $$, changes, click, fail, must, ok, openApp, settle, type, unmountAll, vm, waitFor, withData } from './access-helpers'

const now = () => Math.floor(Date.now() / 1000)

const WATCHLIST = {
  entries: [
    { domain: 'webhook.site', category: 'exfil', strong: true, source: 'Shai-Hulud 1 (09/2025)', note: '', added: 1793700000, added_by: 'migration' },
    { domain: 'jsonkeeper.com', category: 'payload', strong: false, source: 'Contagious Interview (11/2025)', note: 'nur Warnung', added: 1793700000, added_by: 'bewr' },
  ],
  unreadable: null,
  feeds: {
    'newly-registered': { present: true, entries: 812345, updated: now() - 3 * 3600, attempted: now() - 3 * 3600, error: null, days: 14 },
    'threat-intelligence': { present: true, entries: 450000, updated: now() - 30 * 3600, attempted: now() - 600, error: 'tif-onlydomains.txt: HTTP 503' },
  },
  feed_interval_hours: 12,
  young_domain_days: 14,
}

const LEGITIMATE = [
  { domain: 'github.com', note: '', added: null, added_by: null, builtin: true },
  { domain: 'pnpm.io', note: 'pnpm registry', added: 1793700000, added_by: 'bewr', builtin: false },
]

const CHECK = {
  domain: 'npm-cache.example', alert: true, strong: true, harmless: null, legitimate: null, feeds: {},
  signals: [
    { signal: 'lookalike', strong: true, suppressed: false, reason: 'brand name npm in the foreign domain npm-cache.example',
      code: 'brand', params: { brand: 'npm', domain: 'npm-cache.example' } },
    { signal: 'young', strong: false, suppressed: false, reason: 'newly registered (HaGeZi NRD): npm-cache.example',
      code: 'young-feed', params: { domain: 'npm-cache.example' } },
  ],
}

function routes(extra: Record<string, unknown> = {}) {
  return {
    'GET /vms/work/alerts': ok([
      { domain: 'paste.example', tags: ['paste'], count: 2, first: now() - 900, last: now() - 300, seen: true },
      { domain: 'npm-cache.example', tags: ['lookalike', 'young'], count: 1, first: now() - 60, last: now() - 60, seen: false },
    ]),
    'GET /vms/priv/alerts': ok([
      { domain: '169.254.169.254', tags: ['metadata'], count: 4, first: now() - 7200, last: now() - 3600, seen: false },
    ]),
    'GET /watchlist/harmless': ok([{ domain: 'githbu.com', regex: null }]),
    'GET /watchlist': ok(WATCHLIST),
    'GET /watchlist/legitimate': ok(LEGITIMATE),
    ...extra,
  } as Parameters<typeof openApp>[1]
}

beforeEach(async () => {
  resetSessionForTests()
  resetLiveForTests()
  FakeEventSource.reset()
  vi.stubGlobal('EventSource', FakeEventSource)
  await useNuxtApp().$i18n.setLocale('en')
})
afterEach(() => {
  unmountAll()
  resetLiveForTests()
  resetSessionForTests()
})

/** Opens a tab by clicking it, and waits until the address names it. */
async function openTab(key: string) {
  await click(`[data-testid="tab-${key}"]`)
  await waitFor(() => expect(must(`[data-testid="tab-${key}"]`).dataset.active).toBe('true'))
}

function alertRows() {
  return $$('[data-testid="alert-row"]').map(r => [r.dataset.vm, r.dataset.domain, r.dataset.seen])
}

/** The Activity entry of a Watchlist change made in this browser. */
const watchEntry = (code: string) => ({ time: 't', vm: null, actor: 'owner', kind: 'action', action: code, code, outcome: 'ok', description: '' })

describe('Watchlist view', () => {
  it('lists the Alerts of every VM, new ones first, and marks them as seen', async () => {
    let seenAll = false
    const { api } = await openApp('/watchlist', routes({
      'POST /vms/work/alerts/seen': ok({}),
      'POST /vms/priv/alerts/seen': () => { seenAll = true; return ok({}) },
      'GET /vms/priv/alerts': () => ok([{ domain: '169.254.169.254', tags: ['metadata'], count: 4, first: now() - 7200, last: now() - 3600, seen: seenAll }]),
    }))
    expect(alertRows()).toEqual([
      ['work', 'npm-cache.example', 'false'],
      ['priv', '169.254.169.254', 'false'],
      ['work', 'paste.example', 'true'],
    ])
    expect(must('[data-testid="alerts-new"]').textContent).toBe('2 new')
    const first = $$('[data-testid="alert-row"]')[0]!
    expect([...first.querySelectorAll('[data-signal]')].map(b => b.textContent)).toEqual(['Lookalike', 'Young domain'])

    await click(first.querySelector('[data-testid="alert-seen"]')!)
    await click('[data-testid="alerts-all-seen"]')
    expect(changes(api.calls)).toEqual([
      { method: 'POST', path: '/vms/work/alerts/seen', body: { domain: 'npm-cache.example' }, csrf: '1' },
      { method: 'POST', path: '/vms/work/alerts/seen', body: {}, csrf: '1' },
      { method: 'POST', path: '/vms/priv/alerts/seen', body: {}, csrf: '1' },
    ])
  })

  it('reads the Alerts again on a "Seen"\'s Activity entry, once, not by itself', async () => {
    const { api, es } = await openApp('/watchlist', routes({ 'POST /vms/work/alerts/seen': ok({}) }))
    const loads = () => api.calls.filter(c => c.path === '/vms/work/alerts').length
    const before = loads()
    await click($$('[data-testid="alert-row"]')[0]!.querySelector('[data-testid="alert-seen"]')!)
    expect(loads()).toBe(before)
    es.emit('activity', watchEntry('mark-seen'))
    await waitFor(() => expect(loads()).toBe(before + 1))
    await new Promise(r => setTimeout(r, 400))
    expect(loads()).toBe(before + 1)
  })

  it('reloads the Alerts when a new one arrives live', async () => {
    const { api, es } = await openApp('/watchlist', routes())
    const loads = () => api.calls.filter(c => c.path === '/vms/work/alerts').length
    const before = loads()
    es.emit('alert', { time: '2026-11-03T12:00:00Z', vm: 'work', domain: 'x.example', signals: ['young'] })
    await waitFor(() => expect(loads()).toBe(before + 1))
  })

  describe('follows the Activity', () => {
    const entry = (action: string) => ({ time: '2026-11-03T12:00:00Z', vm: null, actor: 'root', kind: 'watchlist', action, code: action, outcome: 'ok', description: '' })
    // only what the open tab shows is read: Alerts with the Harmless marks, or the two lists (and the Feeds)
    async function open(tab = 'alerts') {
      const opened = await openApp(`/watchlist?tab=${tab}`, routes())
      const loads = () => ({
        harmless: opened.api.calls.filter(c => c.path === '/watchlist/harmless').length,
        watchlist: opened.api.calls.filter(c => c.path === '/watchlist').length,
        legitimate: opened.api.calls.filter(c => c.path === '/watchlist/legitimate').length,
        alerts: opened.api.calls.filter(c => c.path === '/vms/work/alerts').length,
      })
      return { ...opened, loads, before: loads() }
    }

    it.each([
      ['watch-add', 'watchlist', 'lists'], ['watch-remove', 'watchlist', 'lists'], ['watch-set-note', 'watchlist', 'lists'], ['maintenance.feeds', 'watchlist', 'feeds'],
      ['legitimate-add', 'legitimate', 'lists'], ['legitimate-remove', 'legitimate', 'lists'], ['legitimate-set-note', 'legitimate', 'lists'],
      ['mark-harmless', 'harmless', 'alerts'], ['unmark-harmless', 'harmless', 'alerts'], ['mark-seen', 'alerts', 'alerts'],
    ] as const)('%s loads the %s and nothing else', async (code, list, tab) => {
      const { es, loads, before } = await open(tab)
      es.emit('activity', entry(code))
      await waitFor(() => expect(loads()[list]).toBe(before[list] + 1))
      await new Promise(r => setTimeout(r, 400))
      const after = loads()
      for (const other of ['harmless', 'watchlist', 'legitimate', 'alerts'] as const) {
        // a Harmless mark also reloads the Alerts (they leave out harmless destinations)
        if (other !== list && !(list === 'harmless' && other === 'alerts')) expect(after[other], other).toBe(before[other])
      }
    })

    it('ignores other entries, and a hello that resumed', async () => {
      const { es, loads, before } = await open()
      es.emit('activity', entry('something-else'))
      es.emit('hello', { stream: 'x', resumed: true })
      await new Promise(r => setTimeout(r, 500))
      expect(loads()).toEqual(before)
    })

    it('loads the lists and the Alerts that are open after a reconnect without resume', async () => {
      const { es, loads, before } = await open('lists')
      es.emit('hello', { stream: 'y', resumed: false })
      await waitFor(() => expect(loads()).toMatchObject({ watchlist: before.watchlist + 1, legitimate: before.legitimate + 1 }))
      // the Harmless marks and the Alerts belong to another tab: not read while it is closed
      expect(loads().harmless).toBe(before.harmless)
    })

    it('reads the Alerts again when their tab opens again (no event says that they changed)', async () => {
      const { loads, before } = await open('alerts')
      await openTab('feeds')
      await openTab('alerts')
      // at most once a second (their spacing)
      await vi.waitFor(() => expect(loads().alerts).toBeGreaterThan(before.alerts), { timeout: 3000 })
    })

    it('loads the Harmless marks and the Alerts of the open Alerts tab after a reconnect without resume', async () => {
      const { es, loads, before } = await open('alerts')
      es.emit('hello', { stream: 'y', resumed: false })
      await waitFor(() => expect(loads().harmless).toBe(before.harmless + 1))
      // the Alerts at most once a second (their spacing)
      await waitFor(() => expect(loads().alerts).toBeGreaterThan(before.alerts))
      // the Watchlist too, in every tab: the page says above the tabs when it cannot be read
      await waitFor(() => expect(loads().watchlist).toBe(before.watchlist + 1))
      expect(loads().legitimate).toBe(before.legitimate)
    })
  })

  it('words the reasons of the Signals in German, and keeps the English text it cannot word', async () => {
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=odd.example': ok({
        ...CHECK, domain: 'odd.example',
        signals: [
          ...CHECK.signals,
          { signal: 'exfil', strong: true, suppressed: false, reason: 'Watchlist: odd.example (Shai-Hulud 1)', code: 'watchlist', params: { domain: 'odd.example', source: 'Shai-Hulud 1' } },
          { signal: 'raw-ip', strong: true, suppressed: false, reason: 'IP address instead of a domain', code: 'raw-ip', params: {} },
          // a code without the parameter it needs, a code and a Signal this UI does not know,
          // a reason without a code (a classifier from before), a Signal from before #69
          { signal: 'c2', strong: true, suppressed: false, reason: 'Watchlist: no domain given', code: 'watchlist', params: {} },
          { signal: 'tld', strong: false, suppressed: false, reason: 'something new', code: 'made-up', params: {} },
          { signal: 'shiny', strong: false, suppressed: false, reason: 'a new Signal', code: 'tld', params: { tld: 'x' } },
          { signal: 'lookalike', strong: true, suppressed: false, reason: 'typo of github (distance 1)' },
          { signal: 'roh-ip', strong: true, suppressed: false, reason: 'IP-Adresse statt Domain', code: 'raw-ip', params: {} },
        ],
      }),
    }))
    await type('[data-testid="check-input"]', 'odd.example')
    await click('[data-testid="check-submit"]')
    await waitFor(() => expect($('[data-testid="check-result"]')).not.toBeNull())
    expect($$('[data-testid="signal-reason"]').map(r => r.textContent!.trim())).toEqual([
      'Der Markenname npm in einer fremden Domain, npm-cache.example',
      'HaGeZi-Liste neu registrierter Domains: npm-cache.example',
      'Watchlist: odd.example (Shai-Hulud 1)',
      'Eine IP-Adresse statt einer Domain',
      'Watchlist: no domain given',
      'something new',
      'a new Signal',
      'typo of github (distance 1)',
      'IP-Adresse statt Domain',
    ])
    // the renamed Signals have names, the old ones show as they are
    const item = (signal: string) => must(`[data-testid="signal-list"] [data-signal="${signal}"]`).textContent!
    expect(item('raw-ip')).toContain('IP-Adresse')
    expect(item('roh-ip')).toContain('roh-ip')
  })

  it('keeps the Alerts shown while a new VM\'s are read, and drops a VM\'s when it goes', async () => {
    let answer: (() => void) | null = null
    const { es } = await openApp('/watchlist', routes({
      'GET /vms/lab/alerts': () => new Promise(resolve => { answer = () => resolve(ok([])) }) as never,
    }))
    expect(alertRows().map(r => r[0]).sort()).toEqual(['priv', 'work', 'work'])
    es.emit('state', { vms: [vm('work'), vm('priv', 'running', { network: 2 }), vm('lab', 'running', { network: 3 })], problems: [] })
    await settle()
    expect(alertRows().map(r => r[0]).sort()).toEqual(['priv', 'work', 'work'])
    answer!()
    await settle()
    es.emit('state', { vms: [vm('work'), vm('lab', 'running', { network: 3 })], problems: [] })
    await settle()
    expect(alertRows().map(r => r[0])).toEqual(['work', 'work'])
  })

  it('names the VM whose Alerts could not be refreshed, and reads every VM\'s again when the page opens', async () => {
    let failing = false
    const { api, es } = await openApp('/watchlist', routes({
      'GET /vms/priv/alerts': () => (failing ? fail(502, 'journal_failed') : ok([])),
    }))
    failing = true
    es.emit('activity', { time: 't', vm: 'priv', actor: 'owner', kind: 'alert', action: 'mark-seen', code: 'mark-seen', outcome: 'ok', description: '' })
    await waitFor(() => expect(must('[data-testid="alerts"]').textContent).toContain('Could not refresh the Alerts of priv;'))
    const reads = () => api.calls.filter(c => c.path === '/vms/work/alerts').length
    const before = reads()
    await useRouter().push('/activity')
    await settle()
    await useRouter().push('/watchlist')
    await settle()
    expect(reads()).toBe(before + 1)
  })

  it('shows failed reads of the domain check, the Legitimate domains and the Harmless marks', async () => {
    await openApp('/watchlist', routes({
      'GET /watchlist/legitimate': fail(502, 'action_failed'),
      'GET /watchlist/harmless': fail(502, 'action_failed'),
      'GET /watchlist/check?domain=odd.example': fail(502, 'action_failed'),
    }))
    expect(must('[data-testid="harmless-read-error"]').textContent).toContain('Could not read the Harmless marks.')
    await openTab('lists')
    expect(must('[data-testid="legitimate-read-error"]').textContent).toContain('Could not read the Legitimate domains.')
    await openTab('check')
    await type('[data-testid="check-input"]', 'odd.example')
    await click('[data-testid="check-submit"]')
    await waitFor(() => expect(must('[data-testid="check-error"]').textContent).toContain('Could not read the check of odd.example.'))
  })

  it('says it added a Legitimate domain also when the list was read again before the answer', async () => {
    let release!: () => void
    let listed = LEGITIMATE
    const { es } = await openApp('/watchlist?tab=lists', routes({
      'GET /watchlist/legitimate': () => ok(listed),
      'POST /watchlist/legitimate': () => new Promise(resolve => { release = () => resolve(ok({ domain: 'mirror.example', builtin: false })) }) as never,
    }))
    await type('[data-testid="legitimate-add-domain"]', 'mirror.example')
    await click('[data-testid="legitimate-add-submit"]')
    listed = [...LEGITIMATE, { domain: 'mirror.example', regex: null, note: '', builtin: false, added: now(), added_by: 'owner' }] as typeof LEGITIMATE
    es.emit('activity', { time: 't', vm: null, actor: 'owner', kind: 'watch', action: 'legitimate-add', code: 'legitimate-add', outcome: 'ok', description: '' })
    await settle()
    release()
    await waitFor(() => expect(document.body.textContent).toContain('mirror.example is a Legitimate domain.'))
    expect(document.body.textContent).not.toContain('mirror.example is a Legitimate domain already.')
  })

  it('shows a failed pattern check that is no refusal with Retry', async () => {
    await openApp('/watchlist', routes({ 'GET /regex/check?list=harmless&regex=%5Ex%24': fail(502, 'action_failed') }))
    const harmless = must('[data-testid="harmless"]')
    await click(harmless.querySelector('[data-testid="entry-kind"] [data-kind="regex"]')!)
    await type('[data-testid="harmless-regex"]', '^x$')
    await click(harmless.querySelector('[data-testid="regex-test"]')!)
    await waitFor(() => expect(must('[data-testid="harmless"] [data-testid="regex-error"]').textContent).toContain('Could not read the check of the pattern.'))
  })

  it('says which VM\'s Alerts could not be read', async () => {
    await openApp('/watchlist', routes({ 'GET /vms/priv/alerts': fail(502, 'journal_failed') }))
    expect(must('[data-testid="alerts"]').textContent).toContain('Could not read the Alerts of priv.')
    expect(must('[data-testid="alerts"]').textContent).toContain('Reading the Host\'s journal failed.')
    expect(alertRows().map(r => r[0])).toEqual(['work', 'work'])
  })

  it('checks a domain: Signals and why, what it means, and marks it harmless', async () => {
    let harmless = [{ domain: 'githbu.com', regex: null as string | null }]
    const { api, es } = await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=npm-cache.example': () => ok(harmless.some(m => m.domain === 'npm-cache.example')
        ? { ...CHECK, harmless: 'npm-cache.example', alert: false, signals: CHECK.signals.map(s => ({ ...s, suppressed: true })) }
        : CHECK),
      'GET /watchlist/harmless': () => ok(harmless),
      'PUT /watchlist/harmless/npm-cache.example': () => { harmless = [...harmless, { domain: 'npm-cache.example', regex: null }]; return ok({}) },
    }))
    await type('[data-testid="check-input"]', ' HTTPS://npm-cache.example/x ')
    await click('[data-testid="check-submit"]')
    const result = must('[data-testid="check-result"]')
    expect(result.dataset.strong).toBe('true')
    expect(result.textContent).toContain('npm-cache.example: strongly suspicious')
    expect(result.textContent).toContain('Reaching it raises an Alert.')
    expect(result.textContent).toContain('It stays blocked, also with an Allowlist entry or in Open web.')
    expect(result.textContent).toContain('Only lifting its Signals on the Host lets it through (--force).')
    expect([...result.querySelectorAll('[data-signal]')].map(s => (s as HTMLElement).dataset.signal)).toEqual(['lookalike', 'young'])
    // each reason worded from its code and parameters, the classifier's English text on hover
    expect($$('[data-testid="signal-reason"]').map(r => r.textContent!.trim())).toEqual([
      'The brand name npm in a foreign domain, npm-cache.example',
      'HaGeZi\'s list of newly registered domains: npm-cache.example',
    ])
    expect($$('[data-testid="signal-reason"]').map(r => r.getAttribute('title'))).toEqual([
      'brand name npm in the foreign domain npm-cache.example', 'newly registered (HaGeZi NRD): npm-cache.example',
    ])

    await click('[data-testid="check-mark-harmless"]')
    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/watchlist/harmless/npm-cache.example', body: undefined, csrf: '1' }])
    // the check and the marks are read again through the change's own Activity entry
    es.emit('activity', watchEntry('mark-harmless'))
    await waitFor(() => expect(must('[data-testid="check-result"]').textContent).toContain('marked harmless (npm-cache.example)'))
    expect(must('[data-testid="check-result"]').textContent).toContain('It raises no Alerts (harmless mark).')
    expect(must('[data-testid="check-result"]').textContent).toContain('It stays blocked, also with an Allowlist entry or in Open web.')
    // the marks belong to the Alerts tab
    await openTab('alerts')
    await waitFor(() => expect($$('[data-testid="harmless-row"]').map(r => r.dataset.domain)).toEqual(['githbu.com', 'npm-cache.example']))
  })

  it('adds a Harmless mark and removes one only after confirmation', async () => {
    const { api, es } = await openApp('/watchlist', routes({
      'PUT /watchlist/harmless/false-positive.example': ok({}),
      'DELETE /watchlist/harmless/githbu.com': ok({}),
    }))
    const alertReads = () => api.calls.filter(c => c.path === '/vms/work/alerts').length
    const markReads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/watchlist/harmless').length
    const before = [alertReads(), markReads()]
    await type('[data-testid="harmless-input"]', 'False-Positive.example')
    await click('[data-testid="harmless-add"]')
    await click('[data-testid="harmless-row"][data-domain="githbu.com"] [data-testid="harmless-remove"]')
    expect(document.body.textContent).toContain('Remove the harmless mark of githbu.com?')
    expect(changes(api.calls).filter(c => c.method === 'DELETE')).toEqual([])
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([
      { method: 'PUT', path: '/watchlist/harmless/false-positive.example', body: undefined, csrf: '1' },
      { method: 'DELETE', path: '/watchlist/harmless/githbu.com', body: undefined, csrf: '1' },
    ])
    // the marks and the Alerts are read again on the changes' Activity entries, once, not by the
    // view: harmless destinations raise no Alerts
    expect([alertReads(), markReads()]).toEqual(before)
    es.emit('activity', watchEntry('unmark-harmless'))
    await waitFor(() => expect([alertReads(), markReads()]).toEqual([before[0]! + 1, before[1]! + 1]))
    await new Promise(r => setTimeout(r, 400))
    expect([alertReads(), markReads()]).toEqual([before[0]! + 1, before[1]! + 1])
  })

  it('shows the Feeds\' state and the hand-maintained Watchlist', async () => {
    await openApp('/watchlist?tab=feeds', routes())
    const feeds = must('[data-testid="watchlist-feeds"]')
    expect(feeds.textContent).toContain('Fetched every 12 hours.')
    expect($$('[data-testid="feed"]').map(f => f.dataset.feed)).toEqual(['threat-intelligence', 'newly-registered'])
    const ti = must('[data-feed="threat-intelligence"]')
    expect(ti.querySelector('[data-testid="feed-state"]')!.textContent).toBe('last fetch failed')
    expect(ti.querySelector('[data-testid="feed-error"]')!.textContent).toContain('tif-onlydomains.txt: HTTP 503')
    expect(ti.textContent).toContain('450,000 entries')
    const nrd = must('[data-feed="newly-registered"]')
    expect(nrd.querySelector('[data-testid="feed-state"]')!.textContent).toBe('current')
    expect(nrd.textContent).toContain('registered in the last 14 days')
    expect(nrd.textContent).toContain('updated 3 h ago')
    await openTab('lists')
    expect($$('[data-testid="watchlist-entry"]').map(e => e.dataset.domain)).toEqual(['webhook.site', 'jsonkeeper.com'])
    expect(must('[data-testid="watchlist-entry"][data-domain="jsonkeeper.com"]').textContent).toContain('warning only')
  })

  it('says who added an entry and when, but not for those the Release or a migration brought', async () => {
    const added = { note: '', added: 1793700000 }
    await openApp('/watchlist?tab=lists', routes({
      'GET /watchlist': ok({ ...WATCHLIST, entries: [
        { ...WATCHLIST.entries[0], added_by: 'release' }, { ...WATCHLIST.entries[1], added_by: 'migration' },
        { domain: 'catbox.moe', category: 'paste', strong: true, source: '', ...added, added_by: 'bewr' }] }),
      'GET /watchlist/legitimate': ok([
        { domain: 'pnpm.io', ...added, added_by: 'release', builtin: false },
        { domain: 'npmjs.org', ...added, added_by: 'migration', builtin: false },
        { domain: 'huggingface.co', ...added, added_by: 'bewr', builtin: false }]),
    }))
    const said = (selector: string) => $$(selector).map(e => [e.dataset.domain, e.textContent!.includes('added by')])
    expect(said('[data-testid="watchlist-entry"]')).toEqual([['webhook.site', false], ['jsonkeeper.com', false], ['catbox.moe', true]])
    expect(said('[data-testid="legitimate-row"]')).toEqual([['huggingface.co', true], ['npmjs.org', false], ['pnpm.io', false]])
  })

  it('adds a Watchlist entry and changes a note', async () => {
    const { api, es } = await openApp('/watchlist?tab=lists', routes({
      'POST /watchlist/entries': ok({}),
      'PUT /watchlist/entries/jsonkeeper.com/note': ok({}),
    }))
    await type('[data-testid="watch-add-domain"]', ' Drop.Example ')
    await type('[data-testid="watch-add-source"]', 'incident 11/2026')
    await click('[data-testid="watch-add-submit"]')
    await click('[data-testid="watchlist-entry"][data-domain="jsonkeeper.com"] [data-testid="watch-note-edit"]')
    await type('[data-testid="watch-note-input"]', ' seen in work ')
    await click('[data-testid="watch-note-save"]')
    expect(changes(api.calls)).toEqual([
      { method: 'POST', path: '/watchlist/entries', body: { domain: 'drop.example', category: 'exfil', source: 'incident 11/2026' }, csrf: '1' },
      { method: 'PUT', path: '/watchlist/entries/jsonkeeper.com/note', body: { note: 'seen in work' }, csrf: '1' },
    ])
    // the list is read again through the changes' Activity entries, not by the view
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/watchlist').length
    expect(reads()).toBe(1)
    es.emit('activity', watchEntry('watch-set-note'))
    await waitFor(() => expect(reads()).toBe(2))
  })

  it('removes a weak Watchlist entry after asking; a strong one only shows the command for the Host', async () => {
    const { api } = await openApp('/watchlist?tab=lists', routes({ 'DELETE /watchlist/entries/jsonkeeper.com': ok({}) }))
    const strong = must('[data-testid="watchlist-entry"][data-domain="webhook.site"]')
    expect(strong.querySelector('[data-testid="watch-remove"]')).toBeNull()
    await click(strong.querySelector('[data-testid="watch-remove-locked"]')!)
    expect(must('[data-testid="watch-remove-cli"]').textContent).toContain('sudo agentbox watch-remove webhook.site --force')
    expect($('[data-testid="confirm-action"]')).toBeNull()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await settle()

    await click('[data-testid="watchlist-entry"][data-domain="jsonkeeper.com"] [data-testid="watch-remove"]')
    expect(document.body.textContent).toContain('Remove jsonkeeper.com from the Watchlist?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'DELETE', path: '/watchlist/entries/jsonkeeper.com', body: undefined, csrf: '1' }])
  })

  it('says when the Watchlist on the Host cannot be read and the proxy lets nothing through; the Feeds still show', async () => {
    await openApp('/watchlist?tab=lists', routes({
      'GET /watchlist': ok({ ...WATCHLIST, entries: [], unreadable: '/etc/agentbox/watchlist.json: not valid JSON' }),
    }))
    const alert = must('[data-testid="hand-list-unreadable"]')
    expect(alert.textContent).toContain('The proxy lets nothing through until it is fixed on the Host.')
    expect(alert.textContent).toContain('/etc/agentbox/watchlist.json: not valid JSON')
    expect($('[data-testid="hand-list-error"]')).toBeNull()
    expect($$('[data-testid="watchlist-entry"]')).toEqual([])
    await openTab('feeds')
    expect($$('[data-testid="feed"]').map(f => f.dataset.feed)).toEqual(['threat-intelligence', 'newly-registered'])
  })

  it('says so above the tabs, in every tab, also where the owner lands', async () => {
    await openApp('/watchlist', routes({
      'GET /watchlist': ok({ ...WATCHLIST, entries: [], unreadable: '/etc/agentbox/watchlist.json: not valid JSON' }),
    }))
    for (const key of ['alerts', 'check', 'lists', 'feeds']) {
      await openTab(key)
      const alert = must('[data-testid="hand-list-unreadable"]')
      expect(alert.getAttribute('role')).toBe('alert')
      expect(alert.textContent).toContain('The proxy lets nothing through until it is fixed on the Host.')
      // above the tab row
      expect(alert.compareDocumentPosition(must('[data-testid="page-tabs"]')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    }
  })

  it('marks the Feeds tab while a Feed is missing or its last fetch failed, in every tab', async () => {
    const fine = Object.fromEntries(Object.entries(WATCHLIST.feeds).map(([name, f]) => [name, { ...f, present: true, error: null, updated: now() - 3600 }]))
    let feeds: Record<string, unknown> = { ...fine, 'newly-registered': { ...fine['newly-registered'], present: false } }
    const { es } = await openApp('/watchlist', routes({ 'GET /watchlist': () => ok({ ...WATCHLIST, feeds }) }))
    await waitFor(() => expect(must('[data-testid="tab-feeds-mark"]').getAttribute('aria-label')).toBe('A Feed is missing, out of date or could not be fetched'))
    feeds = { ...fine, 'threat-intelligence': { ...fine['threat-intelligence'], error: 'HTTP 503' } }
    es.emit('hello', { stream: 'y', resumed: false })
    await settle()
    expect($('[data-testid="tab-feeds-mark"]')).not.toBeNull()
    feeds = fine
    es.emit('hello', { stream: 'z', resumed: false })
    await waitFor(() => expect($('[data-testid="tab-feeds-mark"]')).toBeNull())
    // not fetched for more than two intervals and an hour: the timer may have stopped, and nothing else says so
    feeds = { ...fine, 'newly-registered': { ...fine['newly-registered'], updated: now() - (2 * WATCHLIST.feed_interval_hours + 2) * 3600 } }
    es.emit('hello', { stream: 'q', resumed: false })
    await waitFor(() => expect($('[data-testid="tab-feeds-mark"]')).not.toBeNull())
  })

  it('keeps an entry typed in the Lists tab through a look at another tab', async () => {
    await openApp('/watchlist?tab=lists', routes())
    await type('[data-testid="watch-add-domain"]', 'exfil.example')
    await openTab('check')
    await openTab('lists')
    expect((must('[data-testid="watch-add-domain"]') as HTMLInputElement).value).toBe('exfil.example')
  })

  it('shows a failed read of the Watchlist once, above the tabs, in every tab', async () => {
    await openApp('/watchlist', routes({ 'GET /watchlist': fail(502, 'action_failed') }))
    for (const key of ['alerts', 'check', 'lists', 'feeds']) {
      await openTab(key)
      const failure = must('[data-testid="hand-list-error"]')
      expect(failure.textContent).toContain('Could not read the Watchlist.')
      expect(failure.compareDocumentPosition(must('[data-testid="page-tabs"]')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      // once: not again in the section that shows what was read
      expect($$('[data-read]')).toHaveLength(1)
    }
  })

  it('shows the command for the Host when a missing Watchlist would be created again', async () => {
    await openApp('/watchlist?tab=lists', routes({
      'GET /watchlist': ok({ ...WATCHLIST, entries: [], unreadable: '/etc/agentbox/watchlist.json missing' }),
      'POST /watchlist/entries': fail(409, 'watchlist_recreate_force_required', 'Creating the Watchlist again would let the proxy pass connections again',
        'Watchlist unreadable, the proxy lets nothing through: /etc/agentbox/watchlist.json is missing; agentbox watch-add with --force on the Host creates it again and so lets the proxy pass connections again. Creating it again only with --force'),
    }))
    await type('[data-testid="watch-add-domain"]', 'drop.example')
    await click('[data-testid="watch-add-submit"]')
    const refusal = must('[data-testid="watch-add-error"]')
    expect($$('[data-testid="watch-add-error"]')).toHaveLength(1)
    expect($('[data-change="failed"]')).toBeNull()
    expect(refusal.textContent).toContain('There is no Watchlist on the Host.')
    expect(refusal.textContent).toContain('Creating it again would let the proxy pass connections again, so only the Host can do it, with --force:')
    expect(refusal.textContent).not.toContain('removed or weakened')
    expect(refusal.textContent).toContain('sudo agentbox watch-add drop.example --category exfil --force')
  })

  it('says when lowering a strong entry needs the Host', async () => {
    await openApp('/watchlist?tab=lists', routes({ 'POST /watchlist/entries': fail(409, 'force_required') }))
    await type('[data-testid="watch-add-domain"]', 'webhook.site')
    await click('[data-testid="watch-add-submit"]')
    const refusal = must('[data-testid="watch-add-error"]')
    expect(refusal.textContent).toContain('only the CLI on the Host can do it')
    expect(refusal.textContent).toContain('A strong entry can only be removed or weakened on the Host:')
    expect(refusal.textContent).toContain('sudo agentbox watch-add webhook.site --category exfil --force')
    // the view words it: once, and nothing of the module's own
    expect($$('[data-testid="watch-add-error"]')).toHaveLength(1)
    expect($('[data-change="failed"]')).toBeNull()
  })

  it('lists the Legitimate domains, the built-in ones without actions', async () => {
    await openApp('/watchlist?tab=lists', routes())
    expect($$('[data-testid="legitimate-row"]').map(r => [r.dataset.domain, r.dataset.builtin])).toEqual([
      ['pnpm.io', 'false'],
      ['github.com', 'true'],
    ])
    const builtin = must('[data-testid="legitimate-row"][data-domain="github.com"]')
    expect(builtin.textContent).toContain('built in')
    expect(builtin.querySelector('[data-testid="legitimate-remove"]')).toBeNull()
    expect(must('[data-testid="legitimate-row"][data-domain="pnpm.io"]').textContent).toContain('pnpm registry')
  })

  it('adds, annotates and removes a Legitimate domain', async () => {
    const { api } = await openApp('/watchlist?tab=lists', routes({
      'POST /watchlist/legitimate': ok({ domain: 'mirror.example', builtin: false }),
      'PUT /watchlist/legitimate/pnpm.io/note': ok({}),
      'DELETE /watchlist/legitimate/pnpm.io': ok({}),
    }))
    await type('[data-testid="legitimate-add-domain"]', 'https://Mirror.Example/simple')
    await type('[data-testid="legitimate-add-note"]', 'Spiegel')
    await click('[data-testid="legitimate-add-submit"]')
    // a new one, not one of the list already
    await waitFor(() => expect(document.body.textContent).toMatch(/mirror\.example.*(added|Legitimate domain)/))
    expect(document.body.textContent).not.toContain('mirror.example is a Legitimate domain already.')
    await click('[data-testid="legitimate-row"][data-domain="pnpm.io"] [data-testid="legitimate-note-edit"]')
    await type('[data-testid="legitimate-note-input"]', 'npm mirror')
    await click('[data-testid="legitimate-note-save"]')
    await click('[data-testid="legitimate-row"][data-domain="pnpm.io"] [data-testid="legitimate-remove"]')
    expect(document.body.textContent).toContain('Remove pnpm.io from the Legitimate domains?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([
      { method: 'POST', path: '/watchlist/legitimate', body: { domain: 'mirror.example', note: 'Spiegel' }, csrf: '1' },
      { method: 'PUT', path: '/watchlist/legitimate/pnpm.io/note', body: { note: 'npm mirror' }, csrf: '1' },
      { method: 'DELETE', path: '/watchlist/legitimate/pnpm.io', body: undefined, csrf: '1' },
    ])
  })

  it('shows the command for the Host when a Legitimate domain would lift strong Signals', async () => {
    await openApp('/watchlist?tab=lists', routes({ 'POST /watchlist/legitimate': fail(409, 'force_required') }))
    await type('[data-testid="legitimate-add-domain"]', 'npm-mirror.example')
    await click('[data-testid="legitimate-add-submit"]')
    const refusal = must('[data-testid="legitimate-add-error"]')
    expect(refusal.textContent).toContain('sudo agentbox legitimate-add npm-mirror.example --force')
    expect($$('[data-testid="legitimate-add-error"]')).toHaveLength(1)
    expect($('[data-change="failed"]')).toBeNull()
  })

  it('adds a Regex entry to each list, tested first, and marks it as one', async () => {
    const drop = '^drop[0-9]+\\.(xyz|top)$'
    const mirrors = '^mirror[0-9]+\\.vendor\\.example$'
    const ci = '^ci[0-9]+\\.builds\\.example$'
    const enc = encodeURIComponent
    const { api } = await openApp('/watchlist?tab=lists', routes({
      'GET /watchlist': ok({ ...WATCHLIST, entries: [...WATCHLIST.entries,
        { domain: null, regex: drop, category: 'paste', strong: true, source: '', note: '', added: 1793700000, added_by: 'bewr' },
        { domain: null, regex: '-cdn.example', category: 'c2', strong: true, source: '', note: '', added: 1793700000, added_by: 'bewr' }] }),
      'GET /watchlist/harmless': ok([{ domain: 'githbu.com', regex: null }, { domain: null, regex: ci }]),
      [`GET /regex/check?list=watchlist&regex=${enc(drop)}&host=drop7.xyz`]: ok({ list: 'watchlist', regex: drop, scope: null, matches: { 'drop7.xyz': true }, preview: null }),
      'POST /watchlist/entries': ok({}),
      [`PUT /watchlist/harmless/regex?regex=${enc(ci)}`]: ok({}),
      [`DELETE /watchlist/harmless/regex?regex=${enc(ci)}`]: ok({}),
      'POST /watchlist/legitimate': ok({ domain: null, regex: mirrors, builtin: false }),
    }))
    // listed verbatim, marked as Regex entries; a strong one only on the Host, with --regex
    const entry = withData('[data-testid="watchlist-entry"]', 'regex', drop)
    expect(entry.querySelector('[data-testid="entry-regex"]')!.textContent).toContain('Regex')
    expect(entry.textContent).toContain(drop)
    await click(entry.querySelector('[data-testid="watch-remove-locked"]')!)
    // the pattern in one word with the option, quoted for the shell where needed
    expect(must('[data-testid="watch-remove-cli"]').textContent).toContain(`sudo agentbox watch-remove --regex='${drop}' --force`)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await settle()
    // ... so that a pattern starting with - is never taken for an option
    await click(withData('[data-testid="watchlist-entry"]', 'regex', '-cdn.example').querySelector('[data-testid="watch-remove-locked"]')!)
    expect(must('[data-testid="watch-remove-cli"]').textContent).toContain('sudo agentbox watch-remove --regex=-cdn.example --force')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await settle()

    // the Watchlist: tested against a host, then added
    const form = must('[data-testid="watch-add"]')
    await click(form.querySelector('[data-testid="entry-kind"] [data-kind="regex"]')!)
    await type('[data-testid="watch-add-regex"]', ` ${drop} `)
    await type('[data-testid="watch-add"] [data-testid="regex-host"]', 'Drop7.xyz')
    await click(form.querySelector('[data-testid="regex-test"]')!)
    const match = must('[data-testid="watch-add"] [data-testid="regex-match"]')
    expect([match.dataset.match, match.textContent!.trim()]).toEqual(['true', 'It matches drop7.xyz.'])
    await click('[data-testid="watch-add-submit"]')

    // a Legitimate domain: it lifts only weak Signals, and says so
    const legitimate = must('[data-testid="legitimate-add"]')
    await click(legitimate.querySelector('[data-testid="entry-kind"] [data-kind="regex"]')!)
    expect(legitimate.textContent).toContain('A Regex entry lifts only weak Signals')
    await type('[data-testid="legitimate-add-regex"]', mirrors)
    await click('[data-testid="legitimate-add-submit"]')

    // a Harmless mark: in the Alerts tab
    await openTab('alerts')
    const harmless = must('[data-testid="harmless"]')
    expect(withData('[data-testid="harmless-row"]', 'regex', ci).querySelector('[data-testid="entry-regex"]')).not.toBeNull()
    await click(harmless.querySelector('[data-testid="entry-kind"] [data-kind="regex"]')!)
    await type('[data-testid="harmless-regex"]', ci)
    await click('[data-testid="harmless-add"]')
    await click(withData('[data-testid="harmless-row"]', 'regex', ci).querySelector('[data-testid="harmless-remove"]')!)
    await click('[data-testid="confirm-action"]')

    expect(changes(api.calls)).toEqual([
      { method: 'POST', path: '/watchlist/entries', body: { regex: drop, category: 'exfil' }, csrf: '1' },
      { method: 'POST', path: '/watchlist/legitimate', body: { regex: mirrors }, csrf: '1' },
      { method: 'PUT', path: `/watchlist/harmless/regex?regex=${enc(ci)}`, body: undefined, csrf: '1' },
      { method: 'DELETE', path: `/watchlist/harmless/regex?regex=${enc(ci)}`, body: undefined, csrf: '1' },
    ])
  })

  it('says why a pattern cannot be an entry, in the UI language', async () => {
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/watchlist', routes({
      'GET /regex/check?list=harmless&regex=(a%2B)%2B': { status: 400, body: { error: { code: 'invalid_pattern', message: 'This pattern cannot be a Regex entry', params: { reason: 'nested-quantifier' } } } },
      'PUT /watchlist/harmless/regex?regex=.*': { status: 400, body: { error: { code: 'pattern_too_broad', message: 'This pattern is too broad', params: { host: 'google.com' } } } },
    }))
    const harmless = must('[data-testid="harmless"]')
    await click(harmless.querySelector('[data-testid="entry-kind"] [data-kind="regex"]')!)
    await type('[data-testid="harmless-regex"]', '(a+)+')
    await click(harmless.querySelector('[data-testid="regex-test"]')!)
    expect(must('[data-testid="harmless"] [data-testid="regex-error"]').textContent)
      .toContain('Dieser Ausdruck kann kein Eintrag sein: ein Quantor oder eine Alternative in einer wiederholten Gruppe')
    // the check's answer, not a failed read: nothing to read again
    expect(must('[data-testid="harmless"] [data-testid="regex-error"]').textContent).not.toContain('Konnte')
    expect(must('[data-testid="harmless"] [data-testid="regex-error"]').querySelector('button')).toBeNull()
    await type('[data-testid="harmless-regex"]', '.*')
    expect($('[data-testid="harmless"] [data-testid="regex-error"]')).toBeNull()
    await click('[data-testid="harmless-add"]')
    expect(must('[data-testid="harmless-error"]').textContent).toContain('Dieser Ausdruck ist zu breit: er passt auf google.com')
  })

  it('names a Regex entry in the check of a domain', async () => {
    await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=drop7.xyz': ok({
        ...CHECK, domain: 'drop7.xyz', harmless: '^drop[0-9]+\\.xyz$', harmless_regex: true, alert: false,
        signals: [{ signal: 'paste', strong: true, suppressed: true, reason: 'Watchlist: pattern ^drop[0-9]+\\.xyz$ (Vorfall)', code: 'watchlist-regex', params: { pattern: '^drop[0-9]+\\.xyz$', source: 'Vorfall' } }],
      }),
    }))
    await type('[data-testid="check-input"]', 'drop7.xyz')
    await click('[data-testid="check-submit"]')
    const result = must('[data-testid="check-result"]')
    expect(result.textContent).toContain('drop7.xyz: marked harmless (Regex entry ^drop[0-9]+\\.xyz$)')
    expect($$('[data-testid="signal-reason"]').map(r => r.textContent!.trim())).toEqual(['Watchlist, Regex entry: ^drop[0-9]+\\.xyz$ (Vorfall)'])
    // a pattern is no mark of the domain itself: removed in the list of marks
    expect($('[data-testid="check-unmark-harmless"]')).toBeNull()
  })

  it('opens the check tab for an Alert\'s destination, filled in and checked, though that tab was never open', async () => {
    const { api } = await openApp('/watchlist', routes({ 'GET /watchlist/check?domain=npm-cache.example': ok(CHECK) }))
    expect($('[data-testid="domain-check"]')).toBeNull()
    await click($$('[data-testid="alert-row"]')[0]!.querySelector('[data-testid="alert-check"]')!)
    await waitFor(() => expect(must('[data-testid="tab-check"]').dataset.active).toBe('true'))
    expect(api.calls.some(c => c.path === '/watchlist/check?domain=npm-cache.example')).toBe(true)
    await waitFor(() => expect($('[data-testid="check-result"]')).not.toBeNull())
    expect((must('[data-testid="check-input"]') as HTMLInputElement).value).toBe('npm-cache.example')
    expect(new URL(location.href).searchParams.get('tab') ?? useRoute().query.tab).toBe('check')
  })

  it('checks another Alert\'s destination in the check tab that is open already, and keeps its state while another tab is open', async () => {
    const { api } = await openApp('/watchlist', routes({
      'GET /watchlist/check?domain=npm-cache.example': ok(CHECK),
      'GET /watchlist/check?domain=169.254.169.254': ok({ ...CHECK, domain: '169.254.169.254', signals: [] }),
    }))
    await click($$('[data-testid="alert-row"]')[0]!.querySelector('[data-testid="alert-check"]')!)
    await waitFor(() => expect($('[data-testid="check-result"]')).not.toBeNull())
    // another tab: the check hides, it does not go
    await openTab('alerts')
    expect(must('[data-testid="domain-check"]').parentElement!.style.display).toBe('none')
    await click($$('[data-testid="alert-row"]').find(r => r.dataset.domain === '169.254.169.254')!.querySelector('[data-testid="alert-check"]')!)
    await waitFor(() => expect(must('[data-testid="check-result"]').textContent).toContain('169.254.169.254'))
    expect((must('[data-testid="check-input"]') as HTMLInputElement).value).toBe('169.254.169.254')
    await openTab('lists')
    await openTab('check')
    expect(must('[data-testid="check-result"]').textContent).toContain('169.254.169.254')
    expect(api.calls.filter(c => c.path === '/watchlist/check?domain=169.254.169.254')).toHaveLength(1)
  })
})

describe('Watchlist tabs', () => {
  const labels = () => $$('[role="tab"]').map(t => t.textContent!.replace(/\s+/g, ' ').trim())

  it('has the tabs Alerts, Check a domain, Lists, Feeds in this order, with the open Alerts counted, and opens Alerts first', async () => {
    await openApp('/watchlist', routes())
    expect(labels()).toEqual(['Alerts 2', 'Check a domain', 'Lists', 'Feeds'])
    expect(must('[data-testid="tab-alerts"]').dataset.active).toBe('true')
    expect(must('[data-testid="tab-alerts-count"]').textContent).toBe('2')
    // Alerts and the Harmless marks together; nothing of the other tabs is mounted
    const panel = must('[role="tabpanel"]')
    expect(panel.getAttribute('aria-labelledby')).toBe('tab-alerts')
    expect(panel.querySelector('[data-testid="alerts"]')).not.toBeNull()
    expect(panel.querySelector('[data-testid="harmless"]')).not.toBeNull()
    for (const id of ['domain-check', 'hand-list', 'legitimate', 'watchlist-feeds']) expect($(`[data-testid="${id}"]`), id).toBeNull()
  })

  it('opens the tab its address names, the others empty, and falls back to Alerts for an unknown one', async () => {
    for (const [tab, shown] of [['check', 'domain-check'], ['lists', 'hand-list'], ['feeds', 'watchlist-feeds']] as const) {
      await openApp(`/watchlist?tab=${tab}`, routes())
      expect(must(`[data-testid="tab-${tab}"]`).dataset.active).toBe('true')
      expect($(`[data-testid="${shown}"]`)).not.toBeNull()
      expect($('[data-testid="alerts"]')).toBeNull()
      unmountAll()
    }
    await openApp('/watchlist?tab=nonsense', routes())
    expect(must('[data-testid="tab-alerts"]').dataset.active).toBe('true')
  })

  it('shows the Handlist, then the Legitimate domains, in the Lists tab', async () => {
    await openApp('/watchlist?tab=lists', routes())
    const panel = must('[data-testid="watchlist-lists"]')
    expect(panel.querySelector('[data-testid="hand-list"]')).not.toBeNull()
    expect(panel.querySelector('[data-testid="legitimate"]')).not.toBeNull()
    // one under the other: each needs the page's width for its columns
    expect(must('[data-testid="hand-list"]').compareDocumentPosition(must('[data-testid="legitimate"]')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(panel.className).not.toContain('grid-cols')
  })

  it('counts the open Alerts also while another tab is open, from the copy the panel uses', async () => {
    const { api, es } = await openApp('/watchlist?tab=feeds', routes())
    expect(must('[data-testid="tab-alerts-count"]').textContent).toBe('2')
    expect(api.calls.filter(c => c.path === '/vms/work/alerts')).toHaveLength(1)
    // a live Alert makes the page read again: the count follows with the tab closed
    es.emit('alert', { time: '2026-11-03T12:00:00Z', vm: 'work', domain: 'x.example', signals: ['young'] })
    await waitFor(() => expect(api.calls.filter(c => c.path === '/vms/work/alerts')).toHaveLength(2))
  })

  it('shows no count when no Alert is open', async () => {
    await openApp('/watchlist', routes({ 'GET /vms/work/alerts': ok([]), 'GET /vms/priv/alerts': ok([]) }))
    expect($('[data-testid="tab-alerts-count"]')).toBeNull()
    expect(labels()[0]).toBe('Alerts')
  })

  it('names its tabs in German', async () => {
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/watchlist', routes())
    expect(labels()).toEqual(['Verdacht 2', 'Domain prüfen', 'Listen', 'Feeds'])
  })
})

describe('Watchlist changes and their failures (#215)', () => {
  beforeEach(async () => {
    resetSessionForTests()
    resetLiveForTests()
    FakeEventSource.reset()
    vi.stubGlobal('EventSource', FakeEventSource)
    await useNuxtApp().$i18n.setLocale('en')
    useState('toasts').value = []
  })
  afterEach(() => {
    unmountAll()
    resetLiveForTests()
    resetSessionForTests()
    useState('toasts').value = []
  })
  const toasts = () => useState<{ title?: string, duration?: number }[]>('toasts').value.map(t => [t.title, t.duration])

  it('a failed Alert marked as seen is a toast that stays, with Details', async () => {
    await openApp('/watchlist', routes({ 'POST /vms/work/alerts/seen': fail(502, 'action_failed', 'agentbox failed') }))
    await click($$('[data-testid="alert-row"]')[0]!.querySelector('[data-testid="alert-seen"]')!)
    expect(toasts()).toEqual([['Could not mark as seen', 0]])
    await waitFor(() => expect($('[data-testid="fault-message"]')?.textContent).toBe('action_failed: agentbox failed'))
  })

  it('a failed harmless mark from the check is a toast that stays', async () => {
    await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=npm-cache.example': ok(CHECK),
      'PUT /watchlist/harmless/npm-cache.example': fail(502, 'action_failed', 'agentbox failed'),
    }))
    await type('[data-testid="check-input"]', 'npm-cache.example')
    await click('[data-testid="check-submit"]')
    await click('[data-testid="check-mark-harmless"]')
    expect(toasts()).toEqual([['The domain could not be marked as harmless', 0]])
  })

  it('a refused harmless mark from the list shows at its form, a refused removal in its dialog', async () => {
    await openApp('/watchlist', routes({
      'PUT /watchlist/harmless/x.example': fail(400, 'invalid_domain', 'Invalid domain'),
      'DELETE /watchlist/harmless/githbu.com': fail(502, 'action_failed', 'agentbox failed'),
    }))
    await type('[data-testid="harmless-input"]', 'x.example')
    await click('[data-testid="harmless-add"]')
    expect(must('[data-testid="harmless-error"] [data-testid="fault-message"]').textContent).toBe('invalid_domain: Invalid domain')
    await click('[data-testid="harmless-row"][data-domain="githbu.com"] [data-testid="harmless-remove"]')
    await click('[data-testid="confirm-action"]')
    expect(must('[data-testid="confirm-body"] [data-testid="fault-message"]').textContent).toBe('action_failed: agentbox failed')
    expect(toasts()).toEqual([])
  })
})

describe('Watchlist changes: one at a time, every VM, the dialogs (#215)', () => {
  beforeEach(async () => {
    resetSessionForTests()
    resetLiveForTests()
    FakeEventSource.reset()
    vi.stubGlobal('EventSource', FakeEventSource)
    await useNuxtApp().$i18n.setLocale('en')
    useState('toasts').value = []
  })
  afterEach(() => {
    unmountAll()
    resetLiveForTests()
    resetSessionForTests()
    useState('toasts').value = []
  })
  const toasts = () => useState<{ title?: string }[]>('toasts').value.map(t => t.title)

  it('while an Alert is marked as seen, no other "Seen" can be clicked', async () => {
    let answer!: () => void
    const { api } = await openApp('/watchlist', routes({
      'POST /vms/work/alerts/seen': () => new Promise(resolve => { answer = () => resolve(ok({})) }),
    }))
    const rows = () => $$('[data-testid="alert-row"]')
    await click(rows()[0]!.querySelector('[data-testid="alert-seen"]')!)
    expect((rows()[1]!.querySelector('[data-testid="alert-seen"]') as HTMLButtonElement).disabled).toBe(true)
    expect((must('[data-testid="alerts-all-seen"]') as HTMLButtonElement).disabled).toBe(true)
    answer()
    await settle()
    expect(changes(api.calls)).toHaveLength(1)
  })

  it('"All seen" marks every VM, also after one failed, each failure its own toast', async () => {
    const { api } = await openApp('/watchlist', routes({
      'POST /vms/work/alerts/seen': fail(502, 'action_failed', 'agentbox failed'),
      'POST /vms/priv/alerts/seen': ok({}),
    }))
    await click('[data-testid="alerts-all-seen"]')
    expect(changes(api.calls).map(c => c.path)).toEqual(['/vms/work/alerts/seen', '/vms/priv/alerts/seen'])
    expect(toasts()).toEqual(['Could not mark as seen'])
  })

  it('marking from the check keeps the checked domain, whatever is typed meanwhile', async () => {
    await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=npm-cache.example': ok(CHECK),
      'PUT /watchlist/harmless/npm-cache.example': ok({}),
    }))
    await type('[data-testid="check-input"]', 'npm-cache.example')
    await click('[data-testid="check-submit"]')
    await type('[data-testid="check-input"]', 'half-typ')
    await click('[data-testid="check-mark-harmless"]')
    expect((must('[data-testid="check-input"] input, input[data-testid="check-input"]') as HTMLInputElement).value).toBe('npm-cache.example')
  })

  it('removes a mark from the check after asking; the check is read again on its Activity entry', async () => {
    let marked = true
    const { api, es } = await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=githbu.com': () => ok({ ...CHECK, domain: 'githbu.com', harmless: marked ? 'githbu.com' : null, alert: !marked }),
      'DELETE /watchlist/harmless/githbu.com': () => { marked = false; return ok({}) },
    }))
    const checks = () => api.calls.filter(c => c.path === '/watchlist/check?domain=githbu.com').length
    await type('[data-testid="check-input"]', 'githbu.com')
    await click('[data-testid="check-submit"]')
    await type('[data-testid="check-input"]', 'other')
    await click('[data-testid="check-unmark-harmless"]')
    await click('[data-testid="confirm-action"]')
    expect(toasts()).toEqual(['Harmless mark of githbu.com removed.'])
    expect($('[data-testid="confirm-body"]')).toBeNull()
    expect((must('[data-testid="check-input"] input, input[data-testid="check-input"]') as HTMLInputElement).value).toBe('githbu.com')
    expect(checks()).toBe(1)
    es.emit('activity', watchEntry('unmark-harmless'))
    await waitFor(() => expect(checks()).toBe(2))
    await waitFor(() => expect(must('[data-testid="check-mark-harmless"]')).toBeTruthy())
  })

  it('a failed removal of a mark from the check shows in its dialog', async () => {
    await openApp('/watchlist?tab=check', routes({
      'GET /watchlist/check?domain=githbu.com': ok({ ...CHECK, domain: 'githbu.com', harmless: 'githbu.com', alert: false }),
      'DELETE /watchlist/harmless/githbu.com': fail(502, 'action_failed', 'agentbox failed'),
    }))
    await type('[data-testid="check-input"]', 'githbu.com')
    await click('[data-testid="check-submit"]')
    await click('[data-testid="check-unmark-harmless"]')
    await click('[data-testid="confirm-action"]')
    expect(must('[data-testid="confirm-body"] [data-testid="fault-message"]').textContent).toBe('action_failed: agentbox failed')
    expect(toasts()).toEqual([])
  })

  it('a refused note of a Watchlist entry and a failed removal of a Legitimate domain show in their dialogs', async () => {
    await openApp('/watchlist?tab=lists', routes({
      'PUT /watchlist/entries/jsonkeeper.com/note': fail(400, 'invalid_note', 'Bad note'),
      'DELETE /watchlist/legitimate/pnpm.io': fail(502, 'action_failed', 'agentbox failed'),
    }))
    await click('[data-testid="watchlist-entry"][data-domain="jsonkeeper.com"] [data-testid="watch-note-edit"]')
    await type('[data-testid="watch-note-input"]', 'x')
    await click('[data-testid="watch-note-save"]')
    expect(must('[data-change="failed"] [data-testid="fault-message"]').textContent).toBe('invalid_note: Bad note')
    document.body.querySelectorAll<HTMLElement>('button').forEach((b) => { if (b.textContent?.trim() === 'Cancel') b.click() })
    await settle()
    await click('[data-testid="legitimate-row"][data-domain="pnpm.io"] [data-testid="legitimate-remove"]')
    await click('[data-testid="confirm-action"]')
    expect(must('[data-testid="confirm-body"] [data-testid="fault-message"]').textContent).toBe('action_failed: agentbox failed')
    expect(toasts()).toEqual([])
  })

  it('a Legitimate domain added is read again once, on its Activity entry', async () => {
    const { api, es } = await openApp('/watchlist?tab=lists', routes({ 'POST /watchlist/legitimate': ok({ added: 1 }) }))
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/watchlist/legitimate').length
    await type('[data-testid="legitimate-add-domain"]', 'mirror.example')
    await click('[data-testid="legitimate-add-submit"]')
    expect(reads()).toBe(1)
    es.emit('activity', watchEntry('legitimate-add'))
    await waitFor(() => expect(reads()).toBe(2))
    await new Promise(r => setTimeout(r, 400))
    expect(reads()).toBe(2)
  })
})
