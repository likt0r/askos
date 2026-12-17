// Changes through the resources module (#215): where a failed change appears, by its kind
// (utils/failures.ts, without a view), and through the app: at the form that sent it, as a toast
// that stays for one without a form, nowhere for one the view words itself or that the sign-in
// page or the connection notice says; Details shows the code and the Host's message, never its
// detail. A change and its own Activity entry read once.
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '~/utils/api'
import { failureDetails, failurePlace } from '~/utils/failures'
import { resourcesForTests } from '~/utils/resources'
import { fakeApi, SIGNED_IN, vm } from './fakes'
import { byTestId, click, exists, openApp, setUp, tearDown } from './vm-helpers'

const OK = (body: unknown = {}) => ({ status: 200, body })
const refusal = (status: number, code: string, message = code, detail?: string) =>
  ({ status, body: { error: { code, message, ...(detail ? { detail } : {}) } } })
const OFFLINE = () => { throw new TypeError('Failed to fetch') }

describe('where a failed change appears (without a view)', () => {
  const refused = new ApiError(409, 'vm_running', 'The VM is running')
  const network = new ApiError(0, 'network', 'The Control Room cannot be reached')
  const signedOut = new ApiError(401, 'unauthenticated', 'Not signed in')

  it('a change sent from a form shows its failure there, a refusal too', () => {
    expect(failurePlace(refused, { form: true, dropped: false })).toBe('form')
    expect(failurePlace(new ApiError(502, 'agentbox_failed', 'x'), { form: true, dropped: false })).toBe('form')
    expect(failurePlace(new TypeError('a bug'), { form: true, dropped: false })).toBe('form')
  })

  it('a change without a form shows its failure as a toast', () => {
    expect(failurePlace(refused, { form: false, dropped: false })).toBe('toast')
    expect(failurePlace(new ApiError(502, 'agentbox_failed', 'x'), { form: false, dropped: false })).toBe('toast')
  })

  it('an ended session is the sign-in page\'s, an unreachable Control Room the connection notice\'s while it is down', () => {
    for (const form of [true, false]) {
      expect(failurePlace(signedOut, { form, dropped: false })).toBe('sign-in')
      expect(failurePlace(network, { form, dropped: true })).toBe('connection')
      // without the connection notice (the stream live, or still connecting) the change's own place says it
      expect(failurePlace(network, { form, dropped: false })).toBe(form ? 'form' : 'toast')
    }
  })

  it('Details are the code and the Host\'s message, never its detail', () => {
    const e = new ApiError(500, 'action_failed', 'agentbox failed', { detail: 'VM secret: hunter2' })
    expect(failureDetails(e)).toBe('action_failed: agentbox failed')
    expect(failureDetails(new ApiError(409, 'build_running', ''))).toBe('build_running')
    expect(failureDetails(network)).toBeNull()
    expect(failureDetails(new Error('not an answer'))).toBeNull()
  })
})

const WORK = vm('work')
const IMAGES = { images: [{ name: 'base', base: true, in_release: true, current: '2', vms: ['work'], running: null, builds: [
  { build: '2', status: 'ok', file: 'base-2.qcow2', current: true, error: null, problems: [], used_by: ['work'], pinned_by: [] }] }],
builds_kept: 3, release: '1.0.0', disks_readable: true }

function toasts() {
  return useState<{ title?: string, duration?: number }[]>('toasts').value
}

describe('a failed change through the app', () => {
  beforeEach(async () => {
    await setUp()
    useState('toasts').value = []
  })
  afterEach(() => {
    tearDown()
    useState('toasts').value = []
  })

  it('without a form: a toast that stays, with Details of the code and message, not the detail', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES),
      'POST /builds': refusal(502, 'action_failed', 'agentbox failed', 'VM secret: hunter2') })
    await openApp('/system?tab=images', [WORK])
    await click('images-rebuild-all')
    expect(toasts().map(t => [t.title, t.duration])).toEqual([['The Build could not be started', 0]])
    await vi.waitFor(() => expect(exists('failure-text')).toBe(true))
    expect(byTestId('failure-text').text()).toContain('agentbox failed')
    expect(byTestId('fault-message').text()).toBe('action_failed: agentbox failed')
    expect(document.body.textContent).not.toContain('hunter2')
    expect(exists('images-start-error')).toBe(false)
  })

  it.each([['build_running', 'A Build is running already.'], ['update_running', 'An update of the Images is running already.']])(
    'a refusal the view words itself (%s): beside its buttons, no toast', async (code, words) => {
      fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /builds': refusal(409, code) })
      await openApp('/system?tab=images', [WORK])
      await click('images-rebuild-all')
      expect(byTestId('images-start-error').text()).toContain(words)
      expect(toasts()).toEqual([])
    })

  it('a refusal that comes back after the Build\'s first event still shows', async () => {
    let answer!: () => void
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES),
      'POST /builds': () => new Promise(resolve => { answer = () => resolve(refusal(409, 'build_running')) }) })
    const { es } = await openApp('/system?tab=images', [WORK])
    await click('images-rebuild-all')
    es.emit('build', { image: 'base', build: '3', status: 'running', step: 'source', started: 't', finished: null, error: null, problems: [], actor: 'timer', unit: 'u' })
    await flushPromises()
    answer()
    await flushPromises()
    expect(byTestId('images-start-error').text()).toContain('A Build is running already.')
  })

  it('the Control Room out of reach while the stream still connects: the toast says it', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /builds': OFFLINE })
    const { es } = await openApp('/system?tab=images', [WORK])
    es.fail()                      // gave up: asks the session, then connects anew
    await flushPromises()
    useLive().state.connection = 'connecting'
    await click('images-rebuild-all')
    expect(api.calls.filter(c => c.method === 'POST' && c.path === '/builds')).toHaveLength(1)
    expect(toasts()).toHaveLength(1)
  })

  it('from a dialog: in the dialog, with Details, never a toast', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /updates': refusal(409, 'update_running', 'An update runs') })
    await openApp('/system?tab=images', [WORK])
    await click('images-update-now')
    await click('confirm-ok')
    const dialog = byTestId('update-now-dialog').element
    expect(dialog.querySelector('[data-testid="confirm-error"]')!.textContent).toContain('An update of the Images is running already.')
    expect(dialog.querySelector('[data-testid="fault-message"]')!.textContent).toBe('update_running: An update runs')
    expect(toasts()).toEqual([])
  })

  it('the Control Room out of reach while the connection is down: only the connection notice', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /builds': OFFLINE })
    const { es } = await openApp('/system?tab=images', [WORK])
    es.drop()
    await flushPromises()
    await click('images-rebuild-all')
    expect(api.calls.filter(c => c.method === 'POST' && c.path === '/builds')).toHaveLength(1)
    expect(toasts()).toEqual([])
    expect(exists('connection-notice')).toBe(true)
  })

  it('the Control Room out of reach while the stream is live: the toast says it', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /builds': OFFLINE })
    await openApp('/system?tab=images', [WORK])
    await click('images-rebuild-all')
    expect(toasts()).toHaveLength(1)
    await vi.waitFor(() => expect(exists('failure-text')).toBe(true))
    expect(exists('fault-details')).toBe(false)       // nothing from the Host to show
  })

  it('a change and its own Activity entry read the resource once', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /updates': { status: 202, body: { started: true } } })
    const { es } = await openApp('/system?tab=images', [WORK])
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/images').length
    await click('images-update-now')
    await click('confirm-ok')
    expect(reads()).toBe(1)
    es.emit('activity', { time: 't', vm: null, actor: 'owner', kind: 'action', action: 'update-now', code: 'update-now', outcome: 'ok', description: '' })
    await flushPromises()
    expect(reads()).toBe(2)
  })

  it('a failure keeps the place it got when it failed, also after the connection came back', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /updates': OFFLINE })
    const { es } = await openApp('/system?tab=images', [WORK])
    await click('images-update-now')
    await click('confirm-ok')
    const dialog = () => byTestId('update-now-dialog').element
    expect(dialog().querySelector('[data-testid="confirm-error"]')!.textContent).toContain('cannot be reached')
    es.drop()
    es.emit('hello', { stream: 'ab12cd34', resumed: true })
    await flushPromises()
    expect(dialog().querySelector('[data-testid="confirm-error"]')!.textContent).toContain('cannot be reached')

    // failed while the connection was down: the connection notice said it, and it stays unsaid
    es.drop()
    await flushPromises()
    await click('confirm-ok')
    expect(api.calls.filter(c => c.method === 'POST' && c.path === '/updates')).toHaveLength(2)
    expect(dialog().querySelector('[data-testid="confirm-error"]')).toBeNull()
    es.emit('hello', { stream: 'ab12cd34', resumed: true })
    await flushPromises()
    expect(dialog().querySelector('[data-testid="confirm-error"]')).toBeNull()
  })

  it('in German', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'POST /builds': refusal(502, 'action_failed', 'agentbox failed') })
    await useNuxtApp().$i18n.setLocale('de')
    await openApp('/system?tab=images', [WORK])
    await click('images-rebuild-all')
    expect(toasts().map(t => t.title)).toEqual(['Der Build konnte nicht gestartet werden'])
  })
})

describe('the GitHub App\'s changes', () => {
  const APPS = { apps: [{ id: 777, slug: 'askos', name: 'Askos', owner: 'likt0r', html_url: null, install_url: null, installations: [], error: null }], missing: [] }
  beforeEach(async () => {
    await setUp()
    useState('toasts').value = []
  })
  afterEach(() => {
    tearDown()
    useState('toasts').value = []
  })

  it('a refused remove shows in its confirm dialog with Details, no toast; the list is not read again by the view', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'GET /github-app': OK(APPS),
      'DELETE /github-app/777': refusal(409, 'github_app_in_use', 'The App is in use') })
    await openApp('/system?tab=github', [WORK])
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/github-app').length
    expect(reads()).toBe(1)
    await click('app-remove-open')
    await click('confirm-action')
    const body = byTestId('confirm-body').element
    expect(body.querySelector('[data-change="failed"]')).not.toBeNull()
    expect(body.querySelector('[data-testid="fault-message"]')!.textContent).toBe('github_app_in_use: The App is in use')
    expect(toasts()).toEqual([])
    expect(reads()).toBe(1)
  })

  it('a removed App is read again through its Activity entry, once', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'GET /github-app': OK(APPS),
      'DELETE /github-app/777': OK({ id: 777, removed: true }) })
    const { es } = await openApp('/system?tab=github', [WORK])
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/github-app').length
    await click('app-remove-open')
    await click('confirm-action')
    expect(reads()).toBe(1)
    es.emit('activity', { time: 't', vm: null, actor: 'owner', kind: 'credentials', action: 'remove-github-app', code: 'remove-github-app', outcome: 'ok', description: '' })
    await vi.waitFor(() => expect(reads()).toBe(2), { timeout: 2000 })
    await new Promise(r => setTimeout(r, 400))       // no second read follows
    expect(reads()).toBe(2)
  })

  it('a saved App is read again through its Activity entry, once', async () => {
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'GET /github-app': OK(APPS),
      'PUT /github-app': OK({ id: 777, added: false }) })
    const { es } = await openApp('/system?tab=github', [WORK])
    const reads = () => api.calls.filter(c => c.method === 'GET' && c.path === '/github-app').length
    await click('app-replace-open')
    await byTestId('app-key').setValue('-----BEGIN RSA PRIVATE KEY-----\nMIIEsecret\n-----END RSA PRIVATE KEY-----')
    await flushPromises()
    await click('app-replace-submit')
    await click('confirm-action')
    expect(api.calls.filter(c => c.method === 'PUT')).toHaveLength(1)
    expect(reads()).toBe(1)
    es.emit('activity', { time: 't', vm: null, actor: 'owner', kind: 'credentials', action: 'set-github-app', code: 'set-github-app', outcome: 'ok', description: '' })
    await vi.waitFor(() => expect(reads()).toBe(2), { timeout: 2000 })
    await new Promise(r => setTimeout(r, 400))       // no second read follows
    expect(reads()).toBe(2)
  })

  it('a key file too large replaces a refusal shown before, never both', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'GET /github-app': OK(APPS),
      'PUT /github-app': refusal(422, 'github_app_rejected') })
    await openApp('/system?tab=github', [WORK])
    await click('app-replace-open')
    await byTestId('app-key').setValue('-----BEGIN RSA PRIVATE KEY-----\nMIIEsecret\n-----END RSA PRIVATE KEY-----')
    await flushPromises()
    await click('app-replace-submit')
    await click('confirm-action')
    expect(document.body.querySelectorAll('[data-testid="app-replace-error"]')).toHaveLength(1)
    const input = byTestId('app-key-file').element as HTMLInputElement
    Object.defineProperty(input, 'files', { value: [new File(['x'.repeat(9000)], 'big.pem')], configurable: true })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    const errors = document.body.querySelectorAll('[data-testid="app-replace-error"]')
    expect(errors).toHaveLength(1)
    expect(errors[0]!.textContent).toContain('That is not the App\'s private key')
    expect(errors[0]!.textContent).not.toContain('GitHub rejected')
  })
})

describe('a VM\'s changes', () => {
  const OKAY = (body: unknown = {}) => ({ status: 200, body })
  beforeEach(async () => {
    await setUp()
    useState('toasts').value = []
  })
  afterEach(() => {
    tearDown()
    useState('toasts').value = []
  })

  it.each([
    ['action-pause', 'POST /vms/work/pause', 'running'],
    ['action-start', 'POST /vms/work/start', 'stopped'],
    ['action-focus', 'POST /vms/work/focus', 'running'],
  ])('a refused lifecycle action without a dialog (%s): a toast that stays, with Details', async (button, route, state) => {
    fakeApi({ 'GET /session': SIGNED_IN, [route]: refusal(409, 'vm_paused', 'The VM is paused') })
    await openApp('/vms/work/web', [vm('work', state, { reset_due: false })])
    await click(button)
    expect(toasts().map(t => [t.title, t.duration])).toEqual([['The action failed', 0]])
    await vi.waitFor(() => expect(exists('fault-message')).toBe(true))
    expect(byTestId('fault-message').text()).toBe('vm_paused: The VM is paused')
  })

  it('a second run while the first is on the way sends nothing', async () => {
    let answer!: () => void
    const api = fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES),
      'PUT /vms/work/image': () => new Promise(resolve => { answer = () => resolve(OKAY({})) }) })
    await openApp('/vms/work/config', [vm('work', 'running', { reset_due: false, image: 'base', build_pin: null })])
    await click('image-change')
    await byTestId('image-dialog').find('[role="radio"][value="2"]').trigger('click')
    await flushPromises()
    await byTestId('image-dialog').trigger('submit')
    await byTestId('image-dialog').trigger('submit')
    await flushPromises()
    expect(api.calls.filter(c => c.method === 'PUT')).toHaveLength(1)
    answer()
    await flushPromises()
  })

  it('a refused Restart from its dialog: in the dialog, no toast', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'POST /vms/work/restart': refusal(409, 'vm_not_running', 'x') })
    await openApp('/vms/work/web', [vm('work', 'running', { reset_due: false })])
    await click('action-restart')
    await click('confirm-ok')
    expect(byTestId('restart-dialog').element.querySelector('[data-change="failed"]')).not.toBeNull()
    expect(toasts()).toEqual([])
  })

  it('a refused name of a new VM shows at the name field, nowhere else', async () => {
    fakeApi({ 'GET /session': SIGNED_IN, 'GET /images': OK(IMAGES), 'GET /settings': OKAY({ settings: {} }),
      'POST /vms': { status: 400, body: { error: { code: 'invalid_name', message: 'x', field: 'name' } } } })
    await openApp('/vms', [WORK])
    await click('vm-create')
    await byTestId('create-name').setValue('lab')
    await flushPromises()
    await byTestId('create-dialog').trigger('submit')
    await flushPromises()
    expect(exists('create-error')).toBe(false)
    expect(byTestId('create-dialog').text()).toContain('VM names have 2 to 16 lowercase letters')
    expect(toasts()).toEqual([])
  })

  it('a secret\'s value is not kept once the change is done', async () => {
    const VALUE = 'sk-very-secret-value-1234'
    fakeApi({ 'GET /session': SIGNED_IN, 'PUT /vms/work/secrets/API_KEY': OKAY({ applies: 'next_start' }) })
    await openApp('/vms/work/config', [vm('work', 'stopped', { reset_due: false, libvirt_state: null, secrets: [] })])
    await click('secret-add')
    await byTestId('secret-name').setValue('API_KEY')
    await byTestId('secret-value').setValue(VALUE)
    await flushPromises()
    await byTestId('secret-dialog').trigger('submit')
    await flushPromises()
    await new Promise(r => setTimeout(r, 10))
    const kept = JSON.stringify(resourcesForTests().client.getMutationCache().getAll().map(m => m.state))
    expect(kept).not.toContain(VALUE)
  })
})
