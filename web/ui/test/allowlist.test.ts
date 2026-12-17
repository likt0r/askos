// The Allowlist view against a fake backend: entries with scope, remaining time, uses and
// note; filter by VM; add, extend, make permanent, remove (asked first); strong-Signal
// destinations refused with their reason; changes from elsewhere reload the list.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { resetSessionForTests } from '~/composables/useSession'
import { resetLiveForTests } from '~/composables/useLive'
import { FakeEventSource } from './fakes'
import { $, $$, changes, click, fail, must, ok, openApp, settle, type, unmountAll, waitFor, withData } from './access-helpers'

const now = () => Math.floor(Date.now() / 1000)

function entries() {
  return [
    { domain: 'crates.io', scope: 'all', expires: null, note: 'Rust crates', added_by: 'Firefox/Linux 192.0.2.36', added: now() - 86400, expired: false, remaining: null, uses_24h: 12 },
    { domain: 'docs.rs', scope: 'work', expires: now() + 2 * 3600 + 330, note: '', added_by: 'root', added: now() - 600, expired: false, remaining: 7500, uses_24h: 1 },
    { domain: 'old.example', scope: 'priv', expires: now() - 10, note: '', added_by: 'root', added: now() - 4000, expired: true, remaining: 0, uses_24h: null },
  ]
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

function row(domain: string) {
  return must(`[data-testid="allowlist-entry"][data-domain="${domain}"]`)
}

/** The Activity entry of an Allowlist change made in this browser. */
const allowEntry = (code: string) => ({ time: 't', vm: null, actor: 'owner', kind: 'allowlist', action: code, code, outcome: 'ok', description: '' })

describe('Allowlist view', () => {
  it('lists every entry with scope, remaining time, uses and note', async () => {
    await openApp('/allowlist', { 'GET /allowlist': ok(entries()) })
    expect($$('[data-testid="allowlist-entry"]').map(r => [r.dataset.domain, r.dataset.scope]))
      .toEqual([['crates.io', 'all'], ['docs.rs', 'work'], ['old.example', 'priv']])
    expect(must('[data-testid="allowlist-count"]').textContent).toContain('3 entries · 2 temporary')

    const crates = row('crates.io')
    expect(crates.querySelector('[data-testid="entry-scope"]')!.textContent).toBe('All VMs')
    expect(crates.querySelector('[data-testid="entry-left"]')!.textContent).toBe('Permanent')
    expect(crates.querySelector('[data-testid="entry-uses"]')!.textContent).toBe('used 12 times in 24 h')
    expect(crates.querySelector('[data-testid="entry-note"]')!.textContent).toContain('Rust crates')
    expect(crates.textContent).toContain('added by Firefox/Linux 192.0.2.36')
    // permanent: nothing to extend
    expect(crates.querySelector('[data-testid="entry-extend"]')).toBeNull()

    const docs = row('docs.rs')
    expect(docs.querySelector('[data-testid="entry-scope"]')!.textContent).toBe('Only work')
    expect(docs.querySelector('[data-testid="entry-left"]')!.textContent).toBe('2 h 5 min left')
    expect(docs.querySelector('[data-testid="entry-uses"]')!.textContent).toBe('used once in 24 h')

    const old = row('old.example')
    expect(old.querySelector('[data-testid="entry-left"]')!.textContent).toBe('Expired')
    expect(old.querySelector('[data-testid="entry-uses"]')!.textContent).toBe('uses unknown')
  })

  it('puts the count and the actions into the top bar, and keeps the filter and the intro above the list', async () => {
    let reads = 0
    await openApp('/allowlist', { 'GET /allowlist': () => { reads++; return ok(entries()) } })
    const bar = must('#page-bar-info')
    expect(bar.querySelector('[data-testid="allowlist-count"]')!.textContent).toContain('3 entries · 2 temporary')
    const actions = must('#page-bar-actions')
    expect(actions.querySelector('[data-testid="allowlist-add-open"]')!.textContent).toContain('Add entry')
    const refresh = actions.querySelector<HTMLElement>('[data-testid="allowlist-refresh"]')!
    expect(refresh.getAttribute('aria-label')).toBe('Refresh')
    // none of them is in the page any more; the filter and the intro are
    const page = must('main')
    expect(page.querySelector('[data-testid="allowlist-count"], [data-testid="allowlist-add-open"], [data-testid="allowlist-refresh"]')).toBeNull()
    expect(page.querySelector('[data-testid="allowlist-filter"]')).not.toBeNull()
    expect(page.textContent).toContain('Domains the VMs may reach')
    const first = page.querySelector('[data-testid="allowlist-entry"]')!
    expect(page.querySelector('[data-testid="allowlist-filter"]')!.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    await click('[data-testid="allowlist-refresh"]')
    await settle()
    expect(reads).toBe(2)
  })

  it('filters by VM through the query', async () => {
    const { api } = await openApp('/allowlist?vm=work', { 'GET /allowlist?vm=work': ok(entries().slice(0, 2)) })
    expect(api.calls.filter(c => c.path.startsWith('/allowlist')).map(c => c.path)).toEqual(['/allowlist?vm=work'])
    expect($$('[data-testid="allowlist-entry"]')).toHaveLength(2)
    expect(must('[data-testid="allowlist-filter"]').textContent).toContain('Applying to work')
  })

  it('adds an entry with scope, duration and note', async () => {
    let list = entries().slice(0, 1)
    const { api, es } = await openApp('/allowlist?vm=work', {
      'GET /allowlist?vm=work': () => ok(list),
      'POST /allowlist': (call) => {
        const b = call.body as Record<string, string>
        list = [...list, { domain: b.domain!, scope: b.scope!, expires: now() + 8 * 3600, note: b.note ?? '', added_by: 'Firefox/Linux', added: now(), expired: false, remaining: 8 * 3600, uses_24h: 0 }]
        return { status: 201, body: list.at(-1) }
      },
    })
    await click('[data-testid="allowlist-add-open"]')
    await type('[data-testid="add-domain"]', ' https://Docs.RS/crate/serde ')
    await click('[data-testid="add-duration"] [data-duration="8h"]')
    await type('[data-testid="add-note"]', 'Rust docs')
    expect(must('[data-testid="add-scope"]').textContent).toContain('Only work')
    await click('[data-testid="add-submit"]')

    expect(changes(api.calls)).toEqual([{ method: 'POST', path: '/allowlist', csrf: '1',
      body: { scope: 'work', domain: 'docs.rs', duration: '8h', note: 'Rust docs' } }])
    // the list is read again through the change's own Activity entry
    es.emit('activity', allowEntry('allow'))
    await waitFor(() => expect($$('[data-testid="allowlist-entry"]').map(r => r.dataset.domain)).toEqual(['crates.io', 'docs.rs']))
    expect($('[data-testid="allowlist-add"]')).toBeNull()
  })

  it('adds a Regex entry only after its preview and an explicit confirmation', async () => {
    const pattern = '^mirror[0-9]+\\.vendor\\.example$'
    const check = `GET /regex/check?list=allowlist&regex=${encodeURIComponent(pattern)}&scope=work`
    const { api } = await openApp('/allowlist?vm=work', {
      'GET /allowlist?vm=work': ok([]),
      [check]: ok({
        list: 'allowlist', regex: pattern, scope: 'work', matches: {},
        preview: { hosts: [
          { host: 'mirror1.vendor.example', allowed: 0, blocked: 3, signals: [], strong: false },
          { host: 'mirror9.vendor.example', allowed: 0, blocked: 1, signals: ['lookalike'], strong: true },
        ], more: 0, watchlist_unreadable: null, truncated: true, reaches_back: now() - 3600, log_unreadable: null },
      }),
      'POST /allowlist': { status: 201, body: {} },
    })
    await click('[data-testid="allowlist-add-open"]')
    await click('[data-testid="allowlist-add"] [data-testid="entry-kind"] [data-kind="regex"]')
    expect($('[data-testid="add-domain"]')).toBeNull()
    await type('[data-testid="add-regex"]', ` ${pattern} `)
    const submit = () => must('[data-testid="add-submit"]') as HTMLButtonElement
    expect(submit().disabled).toBe(true)

    // the preview: what it would allow, and what stays blocked for its strong Signals
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    expect(must('[data-testid="regex-result"]').textContent).toContain('It matches 2 hosts of the proxy log of the last 7 days:')
    expect($$('[data-testid="regex-preview-host"]').map(h => [h.dataset.host, h.dataset.strong])).toEqual([
      ['mirror1.vendor.example', 'false'], ['mirror9.vendor.example', 'true']])
    expect(must('[data-testid="regex-preview-host"][data-host="mirror9.vendor.example"]').textContent).toContain('stays blocked: strong Signals')
    // a VM that filled its log pushed older lines out of what was read: said, with how far back it reaches
    expect(must('[data-testid="regex-preview-truncated"]').textContent)
      .toContain('The log has more lines than the newest 200,000 read, which reach back only to ')
    expect(submit().disabled).toBe(true)
    await click('[data-testid="add-confirm"]')
    expect(submit().disabled).toBe(false)
    // a changed pattern needs its own preview and confirmation
    await type('[data-testid="add-regex"]', `${pattern}x`)
    expect(submit().disabled).toBe(true)
    expect($('[data-testid="regex-result"]')).toBeNull()
    await type('[data-testid="add-regex"]', pattern)
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    await click('[data-testid="add-confirm"]')
    await click('[data-testid="add-submit"]')

    expect(changes(api.calls)).toEqual([{ method: 'POST', path: '/allowlist', csrf: '1',
      body: { scope: 'work', regex: pattern, duration: '1h', confirm: true } }])
  })

  it('keeps the preview that was confirmed: a read of the check after it does not change it', async () => {
    const pattern = '^mirror[0-9]+\\.vendor\\.example$'
    const check = `GET /regex/check?list=allowlist&regex=${encodeURIComponent(pattern)}&scope=work`
    let hosts = [{ host: 'mirror1.vendor.example', allowed: 0, blocked: 3, signals: [], strong: false }]
    const { es } = await openApp('/allowlist?vm=work', {
      'GET /allowlist?vm=work': ok([]),
      [check]: () => ok({ list: 'allowlist', regex: pattern, scope: 'work', matches: {},
        preview: { hosts, more: 0, watchlist_unreadable: null, truncated: false, reaches_back: null, log_unreadable: null } }),
    })
    await click('[data-testid="allowlist-add-open"]')
    await click('[data-testid="allowlist-add"] [data-testid="entry-kind"] [data-kind="regex"]')
    await type('[data-testid="add-regex"]', pattern)
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    await click('[data-testid="add-confirm"]')
    hosts = [...hosts, { host: 'mirror2.vendor.example', allowed: 0, blocked: 1, signals: [], strong: false }]
    es.emit('hello', { stream: 'y', resumed: false })
    await settle()
    expect($$('[data-testid="regex-preview-host"]').map(h => h.dataset.host)).toEqual(['mirror1.vendor.example'])
  })

  it('drops a preview or a refusal that comes back after the pattern changed: no confirmation without its preview', async () => {
    const pattern = '^mirror[0-9]+\\.vendor\\.example$'
    const path = (p: string) => `GET /regex/check?list=allowlist&regex=${encodeURIComponent(p)}&scope=work`
    // the answers come only when the test gives them: requests still on the way
    const pending: Record<string, (a: { status: number, body?: unknown }) => void> = {}
    const later = (p: string) => () => new Promise<{ status: number, body?: unknown }>((resolve) => { pending[p] = resolve })
    await openApp('/allowlist?vm=work', {
      'GET /allowlist?vm=work': ok([]),
      [path(pattern)]: later(pattern),
      [path(`${pattern}x`)]: later(`${pattern}x`),
    })
    const submit = () => must('[data-testid="add-submit"]') as HTMLButtonElement
    await click('[data-testid="allowlist-add-open"]')
    await click('[data-testid="allowlist-add"] [data-testid="entry-kind"] [data-kind="regex"]')
    await type('[data-testid="add-regex"]', pattern)
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    expect(Object.keys(pending)).toEqual([pattern])

    // the pattern changes while its preview is on the way; the preview comes back afterwards
    await type('[data-testid="add-regex"]', `${pattern}x`)
    pending[pattern]!(ok({ list: 'allowlist', regex: pattern, scope: 'work', matches: {},
      preview: { hosts: [], more: 0, watchlist_unreadable: null, truncated: false, log_unreadable: null } }))
    await settle()
    expect($('[data-testid="regex-result"]')).toBeNull()
    await click('[data-testid="add-confirm"]')
    expect(submit().disabled).toBe(true)

    // the same for a refusal, and the new pattern can be checked at once
    expect((must('[data-testid="allowlist-add"] [data-testid="regex-test"]') as HTMLButtonElement).disabled).toBe(false)
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    await type('[data-testid="add-regex"]', pattern)
    pending[`${pattern}x`]!(fail(400, 'pattern_too_broad'))
    await settle()
    expect($('[data-testid="regex-error"]')).toBeNull()
    expect($('[data-testid="regex-result"]')).toBeNull()
    await click('[data-testid="add-confirm"]')
    expect(submit().disabled).toBe(true)
  })

  it('never reuses a preview after a switch to Domain and another scope', async () => {
    const pattern = '^mirror[0-9]+\\.vendor\\.example$'
    const path = (scope: string) => `GET /regex/check?list=allowlist&regex=${encodeURIComponent(pattern)}&scope=${scope}`
    const preview = (scope: string) => ok({ list: 'allowlist', regex: pattern, scope, matches: {},
      preview: { hosts: [], more: 0, watchlist_unreadable: null, truncated: false, reaches_back: now() - 7 * 86400, log_unreadable: null } })
    const { api } = await openApp('/allowlist', {
      'GET /allowlist': ok([]),
      [path('all')]: preview('all'),
      [path('work')]: preview('work'),
      'POST /allowlist': { status: 201, body: {} },
    })
    const submit = () => must('[data-testid="add-submit"]') as HTMLButtonElement
    const kind = (k: string) => click(`[data-testid="allowlist-add"] [data-testid="entry-kind"] [data-kind="${k}"]`)
    await click('[data-testid="allowlist-add-open"]')
    await kind('regex')
    await type('[data-testid="add-regex"]', pattern)
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    expect($('[data-testid="regex-result"]')).not.toBeNull()

    // to Domain (the check is gone), another scope, back to Regex. The scope changes through the
    // select's hidden form control, which takes a value the way autofill gives it: an input event
    await kind('domain')
    const native = must('[data-testid="allowlist-add"] select') as HTMLSelectElement
    if (![...native.options].some(o => o.value === 'work')) native.insertAdjacentHTML('beforeend', '<option value="work">work</option>')
    native.value = 'work'
    native.dispatchEvent(new Event('input', { bubbles: true }))
    await settle()
    expect(must('[data-testid="add-scope"]').textContent).toContain('Only work')
    await kind('regex')
    // the preview made before is not this one's: nothing to confirm
    expect($('[data-testid="regex-result"]')).toBeNull()
    await click('[data-testid="add-confirm"]')
    expect(submit().disabled).toBe(true)

    // only a preview of the scope it has now lets it be added, for that scope
    await click('[data-testid="allowlist-add"] [data-testid="regex-test"]')
    await click('[data-testid="add-confirm"]')
    expect(submit().disabled).toBe(false)
    await click('[data-testid="add-submit"]')
    expect(api.calls.filter(c => c.path.startsWith('/regex/check')).map(c => c.path.split('&scope=')[1])).toEqual(['all', 'work'])
    expect(changes(api.calls)).toEqual([{ method: 'POST', path: '/allowlist', csrf: '1',
      body: { scope: 'work', regex: pattern, duration: '1h', confirm: true } }])
  })

  it('marks a stored pattern the rules refuse, which can still be removed', async () => {
    const row = { domain: null, regex: '.*', scope: 'all', expires: null, note: '', added_by: 'root', added: now() - 60, expired: false, remaining: null, uses_24h: 0,
      refused: 'regex entry .* refused: too broad: it matches google.com, one of the unrelated hosts it must not match' }
    const { api } = await openApp('/allowlist', {
      'GET /allowlist': ok([row, ...entries()]),
      'DELETE /allowlist/all/regex?regex=.*': ok({ removed: true }),
    })
    const r = withData('[data-testid="allowlist-entry"]', 'regex', '.*')
    expect(r.querySelector('[data-testid="entry-refused"]')!.textContent).toContain('refused: counts as nothing')
    expect(row.refused).toContain('too broad')
    expect(withData('[data-testid="allowlist-entry"]', 'domain', 'crates.io').querySelector('[data-testid="entry-refused"]')).toBeNull()
    await click(r.querySelector('[data-testid="entry-remove"]')!)
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'DELETE', path: '/allowlist/all/regex?regex=.*', body: undefined, csrf: '1' }])
  })

  it('shows a Regex entry verbatim, marked as one, and changes it by its pattern', async () => {
    const pattern = '^mirror[0-9]+\\.vendor\\.example$'
    const path = `/allowlist/all/regex/note?regex=${encodeURIComponent(pattern)}`
    const { api } = await openApp('/allowlist', {
      'GET /allowlist': ok([{ domain: null, regex: pattern, scope: 'all', expires: null, note: '', added_by: 'root', added: now() - 60, expired: false, remaining: null, uses_24h: 2 },
        ...entries()]),
      [`PUT ${path}`]: ok({}),
      [`DELETE /allowlist/all/regex?regex=${encodeURIComponent(pattern)}`]: ok({}),
    })
    const r = withData('[data-testid="allowlist-entry"]', 'regex', pattern)
    expect(r.querySelector('[data-testid="entry-regex"]')!.textContent).toContain('Regex')
    expect(r.textContent).toContain(pattern)
    expect(r.querySelector('[data-testid="entry-uses"]')!.textContent).toBe('used 2 times in 24 h')
    await click(r.querySelector('[data-testid="entry-note-edit"]')!)
    await type('[data-testid="note-input"]', 'mirrors')
    await click('[data-testid="note-save"]')
    await click(withData('[data-testid="allowlist-entry"]', 'regex', pattern).querySelector('[data-testid="entry-remove"]')!)
    expect(document.body.textContent).toContain(`Remove ${pattern}?`)
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([
      { method: 'PUT', path, body: { note: 'mirrors' }, csrf: '1' },
      { method: 'DELETE', path: `/allowlist/all/regex?regex=${encodeURIComponent(pattern)}`, body: undefined, csrf: '1' },
    ])
  })

  it('refuses a destination with strong Signals and says why and that only lifting the Signal lets it through', async () => {
    const { api } = await openApp('/allowlist', {
      'GET /allowlist': ok([]),
      'POST /allowlist': fail(409, 'domain_suspicious'),
      'GET /watchlist/check?domain=webhook.site': ok({
        domain: 'webhook.site', alert: true, strong: true, harmless: null, legitimate: null, feeds: {},
        signals: [{ signal: 'exfil', strong: true, suppressed: false, reason: 'Watchlist: webhook.site (Shai-Hulud 1)',
          code: 'watchlist', params: { domain: 'webhook.site', source: 'Shai-Hulud 1' } }],
      }),
    })
    expect(must('[data-testid="allowlist-empty"]').textContent).toContain('The Allowlist is empty.')
    await click('[data-testid="allowlist-add-open"]')
    await type('[data-testid="add-domain"]', 'webhook.site')
    await click('[data-testid="add-duration"] [data-duration="15min"]')
    await click('[data-testid="add-submit"]')

    const refusal = must('[data-testid="refusal"]')
    expect(refusal.textContent).toContain('webhook.site cannot be allowed')
    expect(refusal.textContent).toContain('also with an entry forced on the Host')
    expect(refusal.textContent).toContain('Only lifting the Signal on the Host lets it through')
    expect(refusal.querySelector('[data-signal="exfil"]')!.textContent).toContain('Exfiltration')
    expect(refusal.textContent).toContain('Watchlist: webhook.site (Shai-Hulud 1)')
    // no --force command: no Allowlist entry lets it through (ADR 0021)
    expect(must('[data-testid="refusal-cli"]').textContent).toBe('sudo agentbox check-domain webhook.site')
    expect(refusal.textContent).not.toContain('--force:')
    // the form stays open; nothing was added
    expect($('[data-testid="allowlist-add"]')).not.toBeNull()
    expect(changes(api.calls).map(c => c.path)).toEqual(['/allowlist'])
  })

  it('reads the refused destination\'s Signals again when the Watchlist changes', async () => {
    let source = 'Shai-Hulud 1'
    const { es } = await openApp('/allowlist', {
      'GET /allowlist': ok([]),
      'POST /allowlist': fail(409, 'domain_suspicious'),
      'GET /watchlist/check?domain=webhook.site': () => ok({
        domain: 'webhook.site', alert: true, strong: true, harmless: null, legitimate: null, feeds: {},
        signals: [{ signal: 'exfil', strong: true, suppressed: false, reason: `Watchlist: webhook.site (${source})`,
          code: 'watchlist', params: { domain: 'webhook.site', source } }],
      }),
    })
    await click('[data-testid="allowlist-add-open"]')
    await type('[data-testid="add-domain"]', 'webhook.site')
    await click('[data-testid="add-duration"] [data-duration="15min"]')
    await click('[data-testid="add-submit"]')
    expect(must('[data-testid="refusal"]').textContent).toContain('Shai-Hulud 1')
    source = 'Shai-Hulud 2'
    es.emit('activity', { time: 't', vm: null, actor: 'root', kind: 'watch', action: 'watch-set-note', code: 'watch-set-note', outcome: 'ok', description: '' })
    await waitFor(() => expect(must('[data-testid="refusal"]').textContent).toContain('Shai-Hulud 2'))
  })

  it('extends, makes permanent, edits the note and removes only after confirmation', async () => {
    const { api, es } = await openApp('/allowlist', {
      'GET /allowlist': ok(entries()),
      'POST /allowlist/work/docs.rs/extend': ok({}),
      'POST /allowlist/work/docs.rs/make-permanent': ok({}),
      'PUT /allowlist/all/crates.io/note': ok({}),
      'DELETE /allowlist/all/crates.io': ok({ removed: true }),
    })
    await click(row('docs.rs').querySelector('[data-testid="entry-extend"]')!)
    await click('[data-testid="extend-choices"] [data-duration="1h"]')
    await click(row('docs.rs').querySelector('[data-testid="entry-permanent"]')!)
    await click('[data-testid="confirm-action"]')
    await click(row('crates.io').querySelector('[data-testid="entry-note-edit"]')!)
    await type('[data-testid="note-input"]', 'Rust crates and sparse index ')
    await click('[data-testid="note-save"]')

    await click(row('crates.io').querySelector('[data-testid="entry-remove"]')!)
    expect(document.body.textContent).toContain('Remove crates.io?')
    expect(document.body.textContent).toContain('open tunnels to it are closed')
    expect(changes(api.calls).some(c => c.method === 'DELETE')).toBe(false)
    await click('[data-testid="confirm-action"]')

    expect(changes(api.calls)).toEqual([
      { method: 'POST', path: '/allowlist/work/docs.rs/extend', body: { duration: '1h' }, csrf: '1' },
      { method: 'POST', path: '/allowlist/work/docs.rs/make-permanent', body: undefined, csrf: '1' },
      { method: 'PUT', path: '/allowlist/all/crates.io/note', body: { note: 'Rust crates and sparse index' }, csrf: '1' },
      { method: 'DELETE', path: '/allowlist/all/crates.io', body: undefined, csrf: '1' },
    ])
    // the view reads no list itself after its changes; their Activity entries do
    expect(api.calls.filter(c => c.method === 'GET' && c.path === '/allowlist')).toHaveLength(1)
    es.emit('activity', allowEntry('disallow'))
    await waitFor(() => expect(api.calls.filter(c => c.method === 'GET' && c.path === '/allowlist')).toHaveLength(2))
  })

  it('cancelling the removal sends nothing', async () => {
    const { api } = await openApp('/allowlist', { 'GET /allowlist': ok(entries()) })
    await click(row('crates.io').querySelector('[data-testid="entry-remove"]')!)
    await click(must('[data-testid="confirm-cancel"]'))
    expect(changes(api.calls)).toEqual([])
  })

  it('shows an extension refused for strong Signals with how to find where they come from', async () => {
    useState('toasts').value = []
    await openApp('/allowlist', {
      'GET /allowlist': ok(entries()),
      'POST /allowlist/work/docs.rs/extend': fail(409, 'domain_suspicious'),
      'GET /watchlist/check?domain=docs.rs': ok({ domain: 'docs.rs', alert: true, strong: true, harmless: null, legitimate: null, feeds: {}, signals: [] }),
    })
    await click(row('docs.rs').querySelector('[data-testid="entry-extend"]')!)
    await click('[data-testid="extend-choices"] [data-duration="7d"]')
    expect(must('[data-testid="refusal"]').textContent).toContain('Only lifting the Signal on the Host lets it through')
    expect(must('[data-testid="refusal-cli"]').textContent).toBe('sudo agentbox check-domain docs.rs')
    // the view words it itself: no other failure, no toast
    expect($('[data-change="failed"]')).toBeNull()
    expect(useState<unknown[]>('toasts').value).toEqual([])
  })

  it('shows a permanent entry refused for strong Signals the same way', async () => {
    useState('toasts').value = []
    await openApp('/allowlist', {
      'GET /allowlist': ok(entries()),
      'POST /allowlist/work/docs.rs/make-permanent': fail(409, 'domain_suspicious'),
      'GET /watchlist/check?domain=docs.rs': ok({ domain: 'docs.rs', alert: true, strong: true, harmless: null, legitimate: null, feeds: {}, signals: [] }),
    })
    await click(row('docs.rs').querySelector('[data-testid="entry-permanent"]')!)
    await click('[data-testid="confirm-action"]')
    expect(must('[data-testid="refusal"]').textContent).toContain('Only lifting the Signal on the Host lets it through')
    expect($('[data-change="failed"]')).toBeNull()
    expect(useState<unknown[]>('toasts').value).toEqual([])
  })

  it('reloads when an Allowlist change arrives live (CLI, expiry timer)', async () => {
    const { api, es } = await openApp('/allowlist', { 'GET /allowlist': ok(entries()) })
    const loads = () => api.calls.filter(c => c.path === '/allowlist').length
    expect(loads()).toBe(1)
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'timer', kind: 'build', action: 'x', outcome: 'ok', description: '' })
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'timer', kind: 'allowlist', action: 'allowlist.expired', outcome: 'ok', description: '' })
    await waitFor(() => expect(loads()).toBe(2))
  })

  it('keeps the list shown when reading it again fails, with a notice and Retry', async () => {
    let failing = false
    const { es } = await openApp('/allowlist', { 'GET /allowlist': () => (failing ? fail(502, 'action_failed') : ok(entries())) })
    failing = true
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'timer', kind: 'allowlist', action: 'allowlist.expired', outcome: 'ok', description: '' })
    await waitFor(() => expect(must('[data-testid="allowlist-error"]').dataset.read).toBe('stale'))
    expect($$('[data-testid="allowlist-entry"]').length).toBe(3)
  })

  it('reloads when a VM is deleted (its entries go), not on other actions, and after a reconnect without resume', async () => {
    const { api, es } = await openApp('/allowlist', { 'GET /allowlist': ok(entries()) })
    const loads = () => api.calls.filter(c => c.path === '/allowlist').length
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'root', kind: 'action', action: 'start', code: 'start', outcome: 'ok', description: '' })
    es.emit('hello', { stream: 'x', resumed: true })
    await new Promise(r => setTimeout(r, 500))
    expect(loads()).toBe(1)
    es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'root', kind: 'action', action: 'delete', code: 'delete', outcome: 'ok', description: '' })
    await waitFor(() => expect(loads()).toBe(2))
    es.emit('hello', { stream: 'y', resumed: false })
    await waitFor(() => expect(loads()).toBe(3))
  })

  it('shows a failed load with its translated error', async () => {
    await openApp('/allowlist', { 'GET /allowlist': fail(502, 'journal_failed') })
    expect(must('[data-testid="allowlist-error"]').textContent).toContain('Reading the Host\'s journal failed.')
    await settle()
  })
})

describe('Allowlist changes and their failures (#215)', () => {
  it('a refused note shows in its dialog with Details, never as a toast', async () => {
    useState('toasts').value = []
    await openApp('/allowlist', {
      'GET /allowlist': ok(entries()),
      'PUT /allowlist/all/crates.io/note': fail(400, 'invalid_note', 'The note is too long', 'detail text'),
    })
    await click(row('crates.io').querySelector('[data-testid="entry-note-edit"]')!)
    await type('[data-testid="note-input"]', 'x')
    await click('[data-testid="note-save"]')
    const failure = must('[data-change="failed"]')
    expect(failure.querySelector('[data-testid="fault-message"]')!.textContent).toBe('invalid_note: The note is too long')
    expect(failure.textContent).not.toContain('detail text')
    expect(useState<unknown[]>('toasts').value).toEqual([])
  })

  it('a Control Room out of reach while the connection dropped is said by the connection notice alone', async () => {
    useState('toasts').value = []
    const { api, es } = await openApp('/allowlist?vm=work', {
      'GET /allowlist?vm=work': ok([]),
      'POST /allowlist': () => { throw new TypeError('Failed to fetch') },
    })
    es.drop()
    await settle()
    await click('[data-testid="allowlist-add-open"]')
    await type('[data-testid="add-domain"]', 'docs.rs')
    await click('[data-testid="add-submit"]')
    expect(changes(api.calls).map(c => c.path)).toEqual(['/allowlist'])
    expect($('[data-testid="add-error"]')).toBeNull()
    expect($('[data-testid="connection-notice"]')).not.toBeNull()
    expect(useState<unknown[]>('toasts').value).toEqual([])
  })

})
