// A VM's Workflow grant on its Access tab against a fake backend (ADR 0027): shown from the VM
// object, allowed for a repository of one of its GitHub owners and a chosen time, ended early,
// a refusal at its form and a failed end as a toast; and the GitHub tokens that may change
// workflows marked as such.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { resetSessionForTests } from '~/composables/useSession'
import { resetLiveForTests } from '~/composables/useLive'
import { FakeEventSource } from './fakes'
import { $, changes, click, fail, must, ok, openApp, type, unmountAll, vm } from './access-helpers'

const TOKENS = {
  vm: 'work',
  repositories: [
    { repository: 'likt0r/askos', tokens: 3, last_token: '2026-11-03T11:00:00Z', refused: 0, last_refused: null },
    { repository: 'likt0r/other', tokens: 1, last_token: '2026-11-03T10:00:00Z', refused: 0, last_refused: null },
  ],
  requests: [
    { time: '2026-11-03T11:00:00Z', outcome: 'issued', repository: 'likt0r/askos', request: 'likt0r/askos', reason: null, expires_at: '2026-11-03T12:00:00Z', workflows: true },
    { time: '2026-11-03T10:30:00Z', outcome: 'issued', repository: 'likt0r/askos', request: 'likt0r/askos', reason: null, expires_at: '2026-11-03T11:30:00Z', workflows: true },
    { time: '2026-11-03T10:10:00Z', outcome: 'issued', repository: 'likt0r/askos', request: 'likt0r/askos', reason: null, expires_at: '2026-11-03T11:10:00Z', workflows: false },
    { time: '2026-11-03T10:00:00Z', outcome: 'issued', repository: 'likt0r/other', request: 'likt0r/other', reason: null, expires_at: '2026-11-03T11:00:00Z', workflows: false },
  ],
  truncated: false,
  retention_days: 90,
}

const ROUTES = {
  'GET /github-app': ok({ apps: [], missing: [] }),
  'GET /vms/work/github-tokens?since=-7d': ok(TOKENS),
  'GET /vms': ok({ vms: [], problems: [] }),
}

function workVm(fields: Record<string, unknown> = {}) {
  return vm('work', 'running', { github_owners: ['likt0r', 'acme-corp'], ...fields })
}

const inFuture = (minutes: number) => new Date(Date.now() + minutes * 60000).toISOString().replace(/\.\d{3}Z$/, 'Z')
const box = () => must('[data-testid="workflow-grant"]')
const toasts = () => useState<{ title?: string, duration?: number }[]>('toasts').value.map(t => [t.title, t.duration])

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
})

describe('Workflow grant', () => {
  it('allows workflow changes for a repository of the VM\'s owners for a chosen time, then ends it', async () => {
    const until = inFuture(15)
    const { api } = await openApp('/vms/work/access', {
      ...ROUTES,
      'PUT /vms/work/workflow-grant': ok({ vm: 'work', repository: 'likt0r/askos', minutes: 15, until, message: 'x' }),
      'DELETE /vms/work/workflow-grant': ok({ vm: 'work', ended: true, message: 'x' }),
    }, [workVm()])
    expect(box().dataset.active).toBe('false')
    expect(box().textContent).toContain('Its owner must be one of the VM\'s GitHub owners: likt0r, acme-corp.')
    // 5 minutes unless another time is chosen
    expect([...box().querySelectorAll('[data-minutes]')].map(b => (b as HTMLElement).dataset.minutes)).toEqual(['5', '15', '30', '60'])
    expect(box().querySelector('[data-minutes="5"]')!.getAttribute('aria-checked')).toBe('true')
    const allow = () => must('[data-testid="workflow-grant-allow"]') as HTMLButtonElement
    expect(allow().disabled).toBe(true)

    // a repository of another owner, or not owner/repo, is not sent
    await type('[data-testid="workflow-grant-repository"]', 'evil/repo')
    expect(box().textContent).toContain('evil is not a GitHub owner of this VM.')
    expect(allow().disabled).toBe(true)
    await type('[data-testid="workflow-grant-repository"]', 'likt0r')
    expect(box().textContent).toContain('Enter the repository as owner/repo.')
    expect(allow().disabled).toBe(true)

    // owners are compared case aside, as GitHub does
    await type('[data-testid="workflow-grant-repository"]', ' Likt0r/askos ')
    expect(allow().disabled).toBe(false)
    await click(box().querySelector('[data-minutes="15"]')!)
    await click(allow())
    expect(box().dataset.active).toBe('true')
    expect(must('[data-testid="workflow-grant-state"]').textContent).toMatch(/Tokens for likt0r\/askos may change workflows until .* \((14|15) min left\)\./)
    expect(toasts().map(t => t[0])).toEqual([expect.stringMatching(/^Tokens of work for likt0r\/askos may change workflows until /)])

    await click('[data-testid="workflow-grant-end"]')
    expect(box().dataset.active).toBe('false')
    expect(toasts().at(-1)![0]).toBe('Workflow grant of work ended.')
    expect(changes(api.calls)).toEqual([
      { method: 'PUT', path: '/vms/work/workflow-grant', body: { repository: 'Likt0r/askos', minutes: 15 }, csrf: '1' },
      { method: 'DELETE', path: '/vms/work/workflow-grant', body: undefined, csrf: '1' },
    ])
  })

  it('shows the grant from the VM object and follows it, and a failure to end it as a toast', async () => {
    const vms = [workVm({ workflow_grant: { repository: 'acme-corp/ci', until: inFuture(4) } })]
    const { es } = await openApp('/vms/work/access', { ...ROUTES, 'DELETE /vms/work/workflow-grant': fail(500, 'action_failed') }, vms)
    expect(box().dataset.active).toBe('true')
    expect(box().className).toContain('border-warning')
    expect(must('[data-testid="workflow-grant-state"]').textContent).toMatch(/Tokens for acme-corp\/ci may change workflows until .* \((3|4) min left\)\./)
    // while it runs there is nothing to allow
    expect($('[data-testid="workflow-grant-allow"]')).toBeNull()

    // ending is one button, not a form: its failure is a toast that stays (#215)
    await click('[data-testid="workflow-grant-end"]')
    expect(toasts()).toEqual([['The Workflow grant could not be ended', 0]])
    expect(box().querySelector('[data-change="failed"]')).toBeNull()
    expect(box().dataset.active).toBe('true')

    // ended on the Host: the VM object says so
    es.emit('vm', workVm({ workflow_grant: null }))
    await vi.waitFor(() => expect(box().dataset.active).toBe('false'))
    // a grant that has run out is no grant
    es.emit('vm', workVm({ workflow_grant: { repository: 'acme-corp/ci', until: '2026-01-01T00:00:00Z' } }))
    await vi.waitFor(() => expect($('[data-testid="workflow-grant-allow"]')).not.toBeNull())
    expect(box().dataset.active).toBe('false')
  })

  it('shows a refused grant at its form, in the UI\'s words with Details', async () => {
    const { api } = await openApp('/vms/work/access', {
      ...ROUTES,
      'PUT /vms/work/workflow-grant': fail(400, 'owner_not_allowed', 'The repository\'s owner is not a GitHub owner of the VM'),
    }, [workVm()])
    await type('[data-testid="workflow-grant-repository"]', 'acme-corp/ci')
    await click('[data-testid="workflow-grant-allow"]')
    const failure = must('[data-testid="workflow-grant"] [data-change="failed"]')
    expect(failure.textContent).toContain('The repository\'s owner is not one of this VM\'s GitHub owners.')
    expect(failure.querySelector('[data-testid="fault-message"]')!.textContent).toBe('owner_not_allowed: The repository\'s owner is not a GitHub owner of the VM')
    expect(box().dataset.active).toBe('false')
    expect(toasts()).toEqual([])
    expect(changes(api.calls)).toEqual([{ method: 'PUT', path: '/vms/work/workflow-grant', body: { repository: 'acme-corp/ci', minutes: 5 }, csrf: '1' }])
  })

  it('starts the repository with the VM\'s only owner, and offers nothing without an owner', async () => {
    await openApp('/vms/work/access', ROUTES, [vm('work', 'running', { github_owners: ['likt0r'] })])
    const input = must('[data-testid="workflow-grant-repository"]')
    expect(((input.matches('input') ? input : input.querySelector('input')) as HTMLInputElement).value).toBe('likt0r/')
    unmountAll()

    await openApp('/vms/work/access', ROUTES, [vm('work', 'running', { github_owners: [] })])
    expect(must('[data-testid="workflow-grant-no-owners"]').textContent).toContain('The VM has no GitHub owner')
    expect($('[data-testid="workflow-grant-repository"]')).toBeNull()
    expect($('[data-testid="workflow-grant-allow"]')).toBeNull()
  })

  it('is worded in German as Workflow-Freigabe', async () => {
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/vms/work/access', ROUTES, [workVm({ workflow_grant: { repository: 'likt0r/askos', until: inFuture(5) } })])
    expect(box().querySelector('h3')!.textContent).toContain('Workflow-Freigabe')
    expect(must('[data-testid="workflow-grant-state"]').textContent).toMatch(/Tokens für likt0r\/askos dürfen Workflows ändern bis .* \(noch (4|5) Min\.\)\./)
    expect(must('[data-testid="workflow-grant-end"]').textContent).toContain('Jetzt beenden')
  })
})

describe('GitHub tokens that may change workflows', () => {
  it('are marked on their repository, with how many and until when the last one is valid', async () => {
    await openApp('/vms/work/access', ROUTES, [workVm()])
    const mark = (repository: string) => must(`[data-testid="token-repo"][data-repository="${repository}"]`).querySelector('[data-testid="token-workflows"]')
    expect(mark('likt0r/askos')!.textContent).toContain('2 may change workflows')
    // they expired long ago: no warning any more
    expect(mark('likt0r/askos')!.className).not.toContain('warning')
    expect(mark('likt0r/other')).toBeNull()
  })
})
