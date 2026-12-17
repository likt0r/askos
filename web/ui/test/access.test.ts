// A VM's Access tab and System's GitHub App section against a fake backend: GitHub owners
// (missing Installations marked, edit), the Claude token (checked by the backend, never
// shown again), GitHub tokens and refused requests; every GitHub App with its Installations,
// missing ones, the install links, adding an App, replacing one App's key (asked first, the
// key never shown again) and removing an App.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { resetSessionForTests } from '~/composables/useSession'
import { resetLiveForTests } from '~/composables/useLive'
import { resourcesForTests } from '~/utils/resources'
import { FakeEventSource } from './fakes'
import { $, $$, changes, click, fail, must, ok, openApp, settle, type, unmountAll, vm, waitFor } from './access-helpers'

const TOKEN = 'sk-ant-oat01-' + 'Q'.repeat(90)
const KEY = '-----BEGIN RSA PRIVATE KEY-----\nMIIEsecretsecretsecret\n-----END RSA PRIVATE KEY-----\n'

const APP = {
  apps: [
    {
      id: 777, slug: null, name: null, owner: null, html_url: null, install_url: null, installations: [],
      error: { error: 'github_unavailable', message: 'GitHub answers /app with HTTP 401: Bad credentials', params: { path: '/app', status: 401 } },
    },
    {
      id: 123456, slug: 'agentbox-titan', name: 'Agent Box titan', owner: 'likt0r', html_url: 'https://github.com/apps/agentbox-titan', install_url: 'https://github.com/apps/agentbox-titan/installations/new',
      installations: [
        { id: 1, account: 'likt0r', type: 'User', repository_selection: 'all', suspended: false, html_url: 'https://github.com/settings/installations/1', vms: ['priv', 'work'] },
        { id: 2, account: 'old-org', type: 'Organization', repository_selection: 'selected', suspended: true, html_url: null, vms: [] },
      ],
      error: null,
    },
  ],
  missing: [{ owner: 'acme-corp', vms: ['work'] }],
}
const INSTALL_URL = 'https://github.com/apps/agentbox-titan/installations/new'

function inApp(id: number, testid: string) {
  const el = must(`[data-testid="app-info"][data-app-id="${id}"]`).querySelector(`[data-testid="${testid}"]`)
  if (!el) throw new Error(`not found: ${testid} of App ${id}`)
  return el as HTMLElement
}

const TOKENS = {
  vm: 'work',
  repositories: [
    { repository: 'likt0r/askos', tokens: 5, last_token: '2026-11-03T11:00:00Z', refused: 1, last_refused: '2026-11-03T10:00:00Z' },
    { repository: 'evil/repo', tokens: 0, last_token: null, refused: 2, last_refused: '2026-11-03T09:00:00Z' },
  ],
  requests: [
    { time: '2026-11-03T11:00:00Z', outcome: 'issued', repository: 'likt0r/askos', request: 'likt0r/askos', reason: null, expires_at: '2026-11-03T12:00:00Z' },
    { time: '2026-11-03T10:00:00Z', outcome: 'refused', repository: 'evil/repo', request: 'evil/repo', reason: 'evil is not a GitHub owner of the VM work', reason_code: 'owner-not-allowed', expires_at: null },
    { time: '2026-11-03T09:00:00Z', outcome: 'error', repository: 'evil/repo', request: 'evil/repo', reason: 'TimeoutError(\'timed out\')', reason_code: null, expires_at: null },
  ],
  truncated: false,
  retention_days: 90,
}

function workVm(fields: Record<string, unknown> = {}) {
  return vm('work', 'running', { github_owners: ['likt0r', 'acme-corp'], claude_token_since: '2026-10-01T08:00:00Z', ...fields })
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

const ACCESS = {
  'GET /github-app': ok(APP),
  'GET /vms/work/github-tokens?since=-7d': ok(TOKENS),
  'GET /vms': ok({ vms: [workVm()], problems: [] }),
}

describe('Access tab', () => {
  it('shows the GitHub owners, marking those without an Installation, and saves changes', async () => {
    const { api } = await openApp('/vms/work/access', { ...ACCESS, 'PUT /vms/work/github-owners': ok({ vm: 'work', owners: ['likt0r', 'acme'] }) }, [workVm()])
    expect($$('[data-testid="owners-list"] [data-owner]').map(o => o.dataset.owner)).toEqual(['likt0r', 'acme-corp'])
    expect(must('[data-owner="acme-corp"]').querySelector('[data-testid="owner-missing"]')).not.toBeNull()
    expect(must('[data-owner="likt0r"]').querySelector('[data-testid="owner-missing"]')).toBeNull()
    // the hint about a missing Installation links to the System page's GitHub App tab
    expect(must('a[href="/system?tab=github"]')).not.toBeNull()

    await click('[data-testid="owners-edit"]')
    await click($$('[data-testid="owner-remove"]')[1]!)
    await type('[data-testid="owner-input"]', 'acme')
    await click('[data-testid="owners-save"]')
    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/vms/work/github-owners', body: { owners: ['likt0r', 'acme'] }, csrf: '1' }])
  })

  it('reads the VM list after saving the owners and after storing or removing the Claude token', async () => {
    const { api } = await openApp('/vms/work/access', {
      ...ACCESS,
      'PUT /vms/work/github-owners': ok({ vm: 'work', owners: ['likt0r'] }),
      'PUT /vms/work/claude-token': ok({ vm: 'work', stored: true, length: TOKEN.length }),
      'DELETE /vms/work/claude-token': ok({ vm: 'work', removed: true }),
    }, [workVm()])
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/vms').length
    const before = reads()
    await click('[data-testid="owners-edit"]')
    await click($$('[data-testid="owner-remove"]')[1]!)
    await click('[data-testid="owners-save"]')
    await waitFor(() => expect(reads()).toBe(before + 1))
    await type('[data-testid="claude-input"]', TOKEN)
    await click('[data-testid="claude-submit"]')
    await waitFor(() => expect(reads()).toBe(before + 2))
    await click('[data-testid="claude-remove"]')
    await click('[data-testid="confirm-action"]')
    await waitFor(() => expect(reads()).toBe(before + 3))
  })

  it('stores a Claude token checked by the backend and never shows it again', async () => {
    const { api } = await openApp('/vms/work/access', { ...ACCESS, 'PUT /vms/work/claude-token': ok({ vm: 'work', stored: true, length: TOKEN.length }) }, [workVm()])
    expect(must('[data-testid="claude-since"]').textContent).toContain('A token is stored since')
    const input = must('[data-testid="claude-input"] input, input[data-testid="claude-input"]') as HTMLInputElement
    expect(input.type).toBe('password')
    await type('[data-testid="claude-input"]', TOKEN.slice(0, 50) + '\n' + TOKEN.slice(50))
    await click('[data-testid="claude-submit"]')

    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/vms/work/claude-token', body: { token: TOKEN }, csrf: '1' }])
    expect(input.value).toBe('')
    expect(must('[data-testid="claude-stored"]').textContent).toContain(`Token valid and stored (${TOKEN.length} characters).`)
    expect(must('[data-testid="claude-stored"]').textContent).toContain('work uses it from its next request on, without a restart.')
    expect(document.body.innerHTML).not.toContain(TOKEN.slice(13, 40))
  })

  it('says a refused Claude token changed nothing, and forgets it too', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'PUT /vms/work/claude-token': fail(422, 'claude_token_rejected') }, [workVm()])
    await type('[data-testid="claude-input"]', TOKEN)
    await click('[data-testid="claude-submit"]')
    const error = must('[data-testid="claude-error"]')
    expect(error.textContent).toContain('Anthropic rejected the token.')
    expect(error.textContent).toContain('The stored token stays in use.')
    expect((must('[data-testid="claude-input"] input, input[data-testid="claude-input"]') as HTMLInputElement).value).toBe('')
    expect(document.body.innerHTML).not.toContain(TOKEN.slice(13, 40))
  })

  it('removes the Claude token after asking, and says Anthropic still has to revoke it', async () => {
    const { api } = await openApp('/vms/work/access', { ...ACCESS, 'DELETE /vms/work/claude-token': ok({ vm: 'work', removed: true }) }, [workVm()])
    await click('[data-testid="claude-remove"]')
    expect(changes(api.calls)).toEqual([])
    expect(document.body.textContent).toContain('Remove the Claude token of work?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'DELETE', path: '/vms/work/claude-token', body: undefined, csrf: '1' }])
    await waitFor(() => expect(must('[data-testid="claude-removed"]').textContent).toContain('Claude token of work removed.'))
    expect(must('[data-testid="claude-removed"]').textContent).toContain('revoke it with Anthropic')
  })

  it('offers no removal without a stored token', async () => {
    await openApp('/vms/work/access', ACCESS, [workVm({ claude_token_since: null })])
    expect($('[data-testid="claude-remove"]')).toBeNull()
  })

  it('refuses an API key before sending it', async () => {
    const { api } = await openApp('/vms/work/access', ACCESS, [workVm({ claude_token_since: null })])
    expect(must('[data-testid="claude-since"]').textContent).toContain('No Claude token stored.')
    await type('[data-testid="claude-input"]', 'hello')
    expect((must('[data-testid="claude-submit"]') as HTMLButtonElement).disabled).toBe(true)
    expect(changes(api.calls)).toEqual([])
  })

  it('lists the repositories the VM got tokens for and the refused requests', async () => {
    const { api, es } = await openApp('/vms/work/access', { ...ACCESS, 'GET /vms/work/github-tokens?since=-24h': ok({ ...TOKENS, repositories: [], requests: [] }) }, [workVm()])
    expect($$('[data-testid="token-repo"]').map(r => r.dataset.repository)).toEqual(['likt0r/askos'])
    expect(must('[data-testid="token-repo"]').textContent).toContain('5 tokens')
    expect(must('[data-testid="token-repo"]').textContent).toContain('one refused')
    const refused = $$('[data-testid="token-refused"]')
    expect(refused).toHaveLength(2)
    expect(refused[0]!.textContent).toContain('evil/repo')
    // why, worded from its code (#69), the token service's English text on hover; without a code that text
    const reason = refused[0]!.querySelector('[data-testid="token-reason"]')!
    expect(reason.textContent!.trim()).toBe('its owner is not a GitHub owner of the VM')
    expect(reason.getAttribute('title')).toBe('evil is not a GitHub owner of the VM work')
    expect(refused[1]!.querySelector('[data-testid="token-reason"]')!.textContent!.trim()).toBe('TimeoutError(\'timed out\')')

    // a new request arrives live
    const loads = () => api.calls.filter(c => c.path.startsWith('/vms/work/github-tokens')).length
    es.emit('github-token', { time: 't', vm: 'work', action: 'refused', outcome: 'refused', repository: 'x/y', request: 'x/y', reason: 'r', expires: null })
    await waitFor(() => expect(loads()).toBe(2))
    expect($('[data-testid="refused-none"]')).toBeNull()
  })
})

describe('a VM\'s GitHub tokens through the resources module (#216)', () => {
  it('a failed read shows what could not be read', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'GET /vms/work/github-tokens?since=-7d': fail(502, 'action_failed', 'x') }, [workVm()])
    expect(must('[data-testid="github-tokens"] [data-read="failed"]').textContent).toContain('Could not read the GitHub tokens.')
  })

  it('a github-token event of another VM reads nothing', async () => {
    const { api, es } = await openApp('/vms/work/access', ACCESS, [workVm()])
    const loads = () => api.calls.filter(c => c.path.startsWith('/vms/work/github-tokens')).length
    es.emit('github-token', { time: 't', vm: 'priv', action: 'issued', outcome: 'issued', repository: 'x/y', request: 'x/y', reason: null, expires: null })
    await settle()
    await new Promise(r => setTimeout(r, 300))
    expect(loads()).toBe(1)
  })

})

describe('GitHub App section', () => {
  it('shows every App with its Installations, the VMs relying on each, missing ones and the install link', async () => {
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    await openApp('/system?tab=github', { 'GET /github-app': ok(APP) })
    const section = must('[data-testid="github-app"]')
    expect($$('[data-testid="app-info"]').map(a => a.dataset.appId)).toEqual(['777', '123456'])
    const titan = must('[data-testid="app-info"][data-app-id="123456"]')
    expect(titan.textContent).toContain('Agent Box titan')
    expect(titan.textContent).toContain('App ID 123456')
    // an App GitHub refused stays listed with its error, so it can get a new key or be removed
    expect(inApp(777, 'app-item-error').textContent).toContain('GitHub answers /app with HTTP 401: Bad credentials')
    expect(inApp(777, 'app-remove-open')).toBeTruthy()
    expect($$('[data-testid="installation"]').map(i => i.dataset.account)).toEqual(['likt0r', 'old-org'])
    expect(must('[data-account="likt0r"]').textContent).toContain('VMs: priv, work')
    expect(must('[data-account="old-org"]').textContent).toContain('suspended')
    expect(must('[data-account="old-org"]').textContent).toContain('no VM relies on it')
    expect(must('[data-testid="app-missing"]').textContent).toContain('One missing Installation')
    expect(must('[data-testid="missing-owner"]').textContent).toContain('acme-corp')
    expect(must('[data-testid="missing-owner"]').textContent).toContain('needed by work')
    expect(must('[data-testid="install-url"]').textContent).toBe(INSTALL_URL)
    await click('[data-testid="install-copy"]')
    expect(writeText).toHaveBeenCalledWith(INSTALL_URL)
    expect(section.textContent).toContain('Copied')
  })

  it('adds an App only after confirmation; the key is gone from the page', async () => {
    const { api } = await openApp('/system?tab=github', {
      'GET /github-app': ok(APP),
      'PUT /github-app': ok({ id: 654321, slug: 'org-app', stored: true, added: true }),
    })
    await click('[data-testid="app-add-open"]')
    await type('[data-testid="app-id"]', '654321')
    await type('[data-testid="app-key"]', KEY)
    await click('[data-testid="app-replace-submit"]')
    expect(changes(api.calls)).toEqual([])
    expect(document.body.textContent).toContain('Add the GitHub App?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/github-app', body: { app_id: 654321, private_key: KEY }, csrf: '1' }])
    await waitFor(() => expect(must('[data-testid="app-replaced"]').textContent).toContain('GitHub App 654321 checked and added.'))
    expect($('[data-testid="app-replace"]')).toBeNull()
    expect(document.body.innerHTML).not.toContain('MIIEsecret')
  })

  it('replaces the key of one App, its App ID fixed', async () => {
    const { api } = await openApp('/system?tab=github', {
      'GET /github-app': ok(APP),
      'PUT /github-app': ok({ id: 123456, slug: 'agentbox-titan', stored: true, added: false }),
    })
    await click(inApp(123456, 'app-replace-open'))
    const id = must('[data-testid="app-id"]')
    expect(((id.matches('input') ? id : id.querySelector('input')) as HTMLInputElement).value).toBe('123456')
    expect(((id.matches('input') ? id : id.querySelector('input')) as HTMLInputElement).disabled).toBe(true)
    await type('[data-testid="app-key"]', KEY)
    await click('[data-testid="app-replace-submit"]')
    expect(document.body.textContent).toContain('Replace the key?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/github-app', body: { app_id: 123456, private_key: KEY }, csrf: '1' }])
    await waitFor(() => expect(must('[data-testid="app-replaced"]').textContent).toContain('GitHub App 123456 checked and stored.'))
  })

  it('removes one App only after confirmation, closing a new key begun for it', async () => {
    const { api } = await openApp('/system?tab=github', { 'GET /github-app': ok(APP), 'DELETE /github-app/777': ok({ id: 777, removed: true }) })
    await click(inApp(777, 'app-replace-open'))
    expect($('[data-testid="app-replace"]')).not.toBeNull()
    await click(inApp(777, 'app-remove-open'))
    expect(changes(api.calls)).toEqual([])
    expect(document.body.textContent).toContain('Remove GitHub App 777?')
    await click('[data-testid="confirm-action"]')
    expect(changes(api.calls)).toEqual([{ method: 'DELETE', path: '/github-app/777', body: undefined, csrf: '1' }])
    await waitFor(() => expect($('[data-testid="app-replace"]')).toBeNull())
  })

  it('says a key GitHub rejected changed nothing, and forgets it', async () => {
    await openApp('/system?tab=github', { 'GET /github-app': ok(APP), 'PUT /github-app': fail(422, 'github_app_rejected') })
    await click('[data-testid="app-replace-open"]')
    await type('[data-testid="app-key"]', KEY)
    await click('[data-testid="app-replace-submit"]')
    await click('[data-testid="confirm-action"]')
    const error = must('[data-testid="app-replace-error"]')
    expect(error.textContent).toContain('GitHub rejected the App ID or key. Nothing changed.')
    expect((must('[data-testid="app-key"] textarea, textarea[data-testid="app-key"]') as HTMLTextAreaElement).value).toBe('')
    expect(document.body.innerHTML).not.toContain('MIIEsecret')
  })

  it('says when no App is set up, or GitHub cannot be asked', async () => {
    await openApp('/system?tab=github', { 'GET /github-app': fail(409, 'github_app_missing') })
    expect(must('[data-testid="app-error"]').textContent).toContain('No GitHub App is set up.')
    expect(must('[data-testid="app-add-open"]')).toBeTruthy()
  })
})

describe('GitHub App section follows the Activity', () => {
  const entry = (action: string) => ({ time: '2026-11-03T12:00:00Z', vm: 'work', actor: 'root', kind: 'credentials', action, code: action, outcome: 'ok', description: '' })
  const loads = (api: { calls: { path: string }[] }) => api.calls.filter(c => c.path === '/github-app').length

  it.each(['set-github-app', 'remove-github-app', 'set-owners', 'create', 'delete'])('%s loads the Apps again; others do not', async (code) => {
    const { api, es } = await openApp('/system?tab=github', { 'GET /github-app': ok(APP) })
    expect(loads(api)).toBe(1)
    es.emit('activity', entry('start'))
    await new Promise(r => setTimeout(r, 500))
    expect(loads(api)).toBe(1)
    es.emit('activity', entry(code))
    await waitFor(() => expect(loads(api)).toBe(2))
  })

  it('loads after a reconnect without resume, not after one that resumed', async () => {
    const { api, es } = await openApp('/system?tab=github', { 'GET /github-app': ok(APP) })
    es.emit('hello', { stream: 'y', resumed: true })
    await new Promise(r => setTimeout(r, 500))
    expect(loads(api)).toBe(1)
    es.emit('hello', { stream: 'z', resumed: false })
    await waitFor(() => expect(loads(api)).toBe(2))
  })

  it('keeps an open form and what was typed through a reload', async () => {
    const { api, es } = await openApp('/system?tab=github', { 'GET /github-app': ok(APP) })
    await click('[data-testid="app-add-open"]')
    await type('[data-testid="app-id"]', '654321')
    await type('[data-testid="app-key"]', KEY)
    es.emit('activity', entry('set-owners'))
    await waitFor(() => expect(loads(api)).toBe(2))
    await settle()
    const input = must('[data-testid="app-id"]')
    expect(((input.matches('input') ? input : input.querySelector('input')) as HTMLInputElement).value).toBe('654321')
    expect((must('[data-testid="app-key"] textarea, textarea[data-testid="app-key"]') as HTMLTextAreaElement).value).toBe(KEY)
  })
})

describe('Access changes and their failures (#215)', () => {
  beforeEach(() => {
    useState('toasts').value = []
  })
  const toasts = () => useState<{ title?: string, duration?: number }[]>('toasts').value.map(t => [t.title, t.duration])

  it('a refused Claude token shows at its form with Details, and the token is kept nowhere', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'PUT /vms/work/claude-token': fail(422, 'claude_token_rejected', 'Anthropic rejected the token') }, [workVm()])
    await type('[data-testid="claude-input"]', TOKEN)
    await click('[data-testid="claude-submit"]')
    expect(must('[data-testid="claude-error"] [data-testid="fault-message"]').textContent).toBe('claude_token_rejected: Anthropic rejected the token')
    expect(toasts()).toEqual([])
    const kept = JSON.stringify(resourcesForTests().client.getMutationCache().getAll().map(m => m.state))
    expect(kept).not.toContain(TOKEN.slice(13, 40))
  })

  it('a failed removal of the Claude token shows in its dialog', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'DELETE /vms/work/claude-token': fail(502, 'action_failed', 'agentbox failed') }, [workVm()])
    await click('[data-testid="claude-remove"]')
    await click('[data-testid="confirm-action"]')
    expect(must('[data-testid="confirm-body"] [data-testid="fault-message"]').textContent).toBe('action_failed: agentbox failed')
    expect(toasts()).toEqual([])
  })

  it('refused GitHub owners show at their form with Details', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'PUT /vms/work/github-owners': fail(400, 'invalid_github_owner', 'Invalid owner') }, [workVm()])
    await click('[data-testid="owners-edit"]')
    await type('[data-testid="owner-input"]', 'acme')
    await click('[data-testid="owners-save"]')
    expect(must('[data-testid="github-owners"] [data-testid="fault-message"]').textContent).toBe('invalid_github_owner: Invalid owner')
    expect(toasts()).toEqual([])
  })
})

describe('the GitHub Apps through the resources module (#216)', () => {
  const activity = (code: string) => ({ time: 't', vm: 'work', actor: 'owner', kind: 'action', action: code, code, outcome: 'ok', description: '' })

  it('a VM\'s owners follow a change of the Apps: the missing mark is read again', async () => {
    let missing = [{ owner: 'acme-corp', vms: ['work'] }]
    const { api, es } = await openApp('/vms/work/access', { ...ACCESS, 'GET /github-app': () => ok({ ...APP, missing }) }, [workVm()])
    expect(must('[data-owner="acme-corp"]').querySelector('[data-testid="owner-missing"]')).not.toBeNull()
    missing = []
    es.emit('activity', activity('set-github-app'))
    await waitFor(() => expect(must('[data-owner="acme-corp"]').querySelector('[data-testid="owner-missing"]')).toBeNull())
    expect(api.calls.filter(c => c.path === '/github-app')).toHaveLength(2)
  })

  it('without an App the section says so in its own words, also after the last one was removed', async () => {
    let gone = false
    const { es } = await openApp('/system?tab=github', { 'GET /github-app': () => (gone ? fail(409, 'github_app_missing') : ok(APP)) })
    expect($('[data-testid="app-info"]')).not.toBeNull()
    gone = true
    es.emit('activity', activity('remove-github-app'))
    await waitFor(() => expect($('[data-testid="app-info"]')).toBeNull())
    const notice = must('[data-testid="app-error"]')
    expect(notice.textContent).toContain('No GitHub App is set up.')
    expect(must('[data-testid="github-app"]').querySelector('[data-read]')).toBeNull()
  })

  it('a VM\'s owners show no "no Installation" mark once the last App is gone', async () => {
    let gone = false
    const { es } = await openApp('/vms/work/access', { ...ACCESS,
      'GET /github-app': () => (gone ? fail(409, 'github_app_missing') : ok({ ...APP, missing: [{ owner: 'acme-corp', vms: ['work'] }] })) }, [workVm()])
    expect(must('[data-owner="acme-corp"]').querySelector('[data-testid="owner-missing"]')).not.toBeNull()
    gone = true
    es.emit('activity', activity('remove-github-app'))
    await waitFor(() => expect(must('[data-owner="acme-corp"]').querySelector('[data-testid="owner-missing"]')).toBeNull())
  })

  it('reads the Apps again whenever a view of them opens: an App installed on GitHub tells the Host nothing', async () => {
    const { api } = await openApp('/vms/work/access', { ...ACCESS, 'GET /github-app': ok(APP) }, [workVm()])
    const reads = () => api.calls.filter(c => c.path === '/github-app').length
    expect(reads()).toBe(1)
    await useRouter().push('/system?tab=github')
    await settle()
    expect(reads()).toBe(2)
    await useRouter().push('/vms/work/access')
    await settle()
    expect(reads()).toBe(3)
  })

  it('a failed read shows the read-failure element; a failed read again keeps the overview with its notice; refresh reads again', async () => {
    let answer = () => ok(APP) as unknown
    const { api, es } = await openApp('/system?tab=github', { 'GET /github-app': () => answer() })
    const section = () => must('[data-testid="github-app"]')
    expect(section().querySelector('[data-testid="app-info"]')).not.toBeNull()
    answer = () => fail(502, 'github_unavailable', 'GitHub answers 502')
    es.emit('activity', activity('set-owners'))
    await waitFor(() => expect(section().querySelector('[data-read]')?.getAttribute('data-read')).toBe('stale'))
    expect(section().querySelector('[data-testid="app-info"]')).not.toBeNull()
    answer = () => ok(APP)
    const before = api.calls.filter(c => c.path === '/github-app').length
    await click(section().querySelector<HTMLElement>('[aria-label="Refresh"]')!)
    await waitFor(() => expect(section().querySelector('[data-read]')).toBeNull())
    expect(api.calls.filter(c => c.path === '/github-app').length).toBe(before + 1)
  })

  it('keeps saying no App is set up while it reads again', async () => {
    let release: (() => void) | null = null
    const { api, es } = await openApp('/system?tab=github', { 'GET /github-app': () => (release === null
      ? fail(409, 'github_app_missing')
      : new Promise(resolve => { const r = release!; release = () => { r(); resolve(fail(409, 'github_app_missing')) } })) as never })
    expect(must('[data-testid="app-error"]').textContent).toContain('No GitHub App is set up.')
    release = () => {}
    es.emit('activity', activity('create'))
    await new Promise(r => setTimeout(r, 400))
    expect(api.calls.filter(c => c.path === '/github-app')).toHaveLength(2)
    expect(must('[data-testid="app-error"]').textContent).toContain('No GitHub App is set up.')
    release!()
    await settle()
    expect(must('[data-testid="app-error"]').textContent).toContain('No GitHub App is set up.')
  })

  it('a VM\'s owners show without the mark, and without a failure, when the Apps cannot be read', async () => {
    await openApp('/vms/work/access', { ...ACCESS, 'GET /github-app': fail(502, 'github_unavailable', 'GitHub answers 502') }, [workVm()])
    expect($$('[data-testid="owners-list"] [data-owner]').map(o => o.dataset.owner)).toEqual(['likt0r', 'acme-corp'])
    expect($('[data-testid="owner-missing"]')).toBeNull()
    expect(must('[data-testid="github-owners"]').querySelector('[data-read]')).toBeNull()
  })

  it('a failed first read shows what could not be read, with Retry', async () => {
    let answer = () => fail(502, 'github_unavailable', 'GitHub answers 502') as unknown
    const { api } = await openApp('/system?tab=github', { 'GET /github-app': () => answer() })
    const failed = must('[data-testid="github-app"] [data-read="failed"]')
    expect(failed.textContent).toContain('Could not read the GitHub Apps.')
    answer = () => ok(APP)
    await click(failed.querySelector('button')!)
    await waitFor(() => expect($('[data-testid="app-info"]')).not.toBeNull())
    expect(api.calls.filter(c => c.path === '/github-app')).toHaveLength(2)
  })

  it('no App set up stays so when a later read fails: the removed Apps never come back', async () => {
    let answer = () => ok({ ...APP, missing: [{ owner: 'acme-corp', vms: ['work'] }] }) as unknown
    const { es } = await openApp('/system?tab=github', { 'GET /github-app': () => answer() })
    expect($('[data-testid="app-info"]')).not.toBeNull()
    answer = () => fail(409, 'github_app_missing')
    es.emit('activity', activity('remove-github-app'))
    await waitFor(() => expect($('[data-testid="app-info"]')).toBeNull())
    answer = () => fail(500, 'internal', 'boom')
    es.emit('activity', activity('create'))
    await waitFor(() => expect(must('[data-testid="github-app"] [data-read]').getAttribute('data-read')).toBe('stale'))
    expect($('[data-testid="app-info"]')).toBeNull()
    expect(must('[data-testid="github-app"]').textContent).toContain('No GitHub App is set up.')
  })
})
