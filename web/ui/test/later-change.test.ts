// A VM change that applies later (composables/useLaterChange) without a dialog: what agentbox's
// `applies` makes of a save (the Restart offered, or the dialog closed with a toast that says
// when), a refusal, the Restart, and nothing sent while a change runs. Through the dialogs
// (memory, VM variables, secrets): vm-detail.test.ts.
import { mountSuspended } from '@nuxt/test-utils/runtime'
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { defineComponent, h, ref } from 'vue'
import { ApiError } from '~/utils/api'
import { fakeApi } from './fakes'
import { setUp, tearDown } from './vm-helpers'

const OK = (body: unknown = {}) => ({ status: 200, body })
const SAVED = (applies: string | null | undefined) => OK(applies === undefined ? { vm: 'work' } : { vm: 'work', applies })
const REFUSED = { status: 409, body: { error: { code: 'vm_paused', message: 'The VM is paused' } } }
const WORDS = () => ({ title: 'Saved for work', atNextStart: 'At the next start.' })

function toasts() {
  return useState<{ title?: string, description?: string, color?: string, icon?: string }[]>('toasts').value
}
const sent = (api: ReturnType<typeof fakeApi>) => api.calls.filter(c => c.method !== 'GET').map(c => [c.method, c.path])

let unmount: (() => void) | null = null

/** A dialog of the VM `work` that saves its memory limit, open. */
async function dialog(state = 'running') {
  const open = ref(true)
  const vm = ref({ name: 'work', state })
  let later!: ReturnType<typeof useLater>
  function useLater() {
    const set = useChange('setMemory', { form: true })
    return { set, ...useLaterChange<number>(() => vm.value, open, [set]) }
  }
  const wrapper = await mountSuspended(defineComponent({
    setup() {
      later = useLater()
      return () => h('div')
    },
  }))
  unmount = () => wrapper.unmount()
  const save = (mib = 32768) => later.save(() => later.set.run({ vm: 'work', mib }), mib, WORDS)
  return { ...later, open, vm, save }
}

beforeEach(async () => {
  await setUp()
  useState('toasts').value = []
})
afterEach(() => {
  unmount?.()
  unmount = null
  tearDown()
  useState('toasts').value = []
})

describe('a VM change that applies later', () => {
  it('next_restart: the dialog stays open with what was saved and offers the Restart', async () => {
    const api = fakeApi({ 'PUT /vms/work/memory': SAVED('next_restart'), 'POST /vms/work/restart': OK({ vm: 'work', state: 'running' }) })
    const d = await dialog()
    expect(await d.save()).toBe(true)
    expect([d.open.value, d.saved.value, d.canRestart.value]).toEqual([true, 32768, true])
    expect(toasts()).toEqual([])
    await d.restart()
    expect(sent(api)).toEqual([['PUT', '/vms/work/memory'], ['POST', '/vms/work/restart']])
    expect(d.open.value).toBe(false)
    expect(toasts().map(t => [t.title, t.description, t.color, t.icon])).toEqual([['work restarted', undefined, 'success', 'i-lucide-check']])
  })

  it('next_start: the dialog closes with a toast that says it applies at the next start', async () => {
    const api = fakeApi({ 'PUT /vms/work/memory': SAVED('next_start') })
    const d = await dialog('stopped')
    expect(await d.save()).toBe(true)
    expect([d.open.value, d.saved.value]).toEqual([false, null])
    expect(toasts().map(t => [t.title, t.description, t.color, t.icon])).toEqual([['Saved for work', 'At the next start.', 'success', 'i-lucide-check']])
    expect(sent(api)).toEqual([['PUT', '/vms/work/memory']])
  })

  it.each([['null', null], ['missing', undefined]])('applies %s: the dialog closes with a toast that names no time', async (_, applies) => {
    fakeApi({ 'PUT /vms/work/memory': SAVED(applies) })
    const d = await dialog()
    expect(await d.save()).toBe(true)
    expect([d.open.value, d.saved.value]).toEqual([false, null])
    expect(toasts().map(t => [t.title, t.description])).toEqual([['Saved for work', undefined]])
  })

  it('a refusal keeps the dialog open with its failure, nothing saved, until it is reset', async () => {
    fakeApi({ 'PUT /vms/work/memory': REFUSED })
    const d = await dialog()
    expect(await d.save()).toBe(false)
    expect([d.open.value, d.saved.value]).toEqual([true, null])
    expect((d.failure.value as ApiError).code).toBe('vm_paused')
    expect(toasts()).toEqual([])
    d.reset()
    expect(d.failure.value).toBeNull()
  })

  it('a refused Restart keeps the offer open with its failure', async () => {
    fakeApi({ 'PUT /vms/work/memory': SAVED('next_restart'), 'POST /vms/work/restart': REFUSED })
    const d = await dialog()
    await d.save()
    await d.restart()
    expect([d.open.value, d.saved.value]).toEqual([true, 32768])
    expect((d.failure.value as ApiError).code).toBe('vm_paused')
    expect(toasts()).toEqual([])
    d.reset()
    expect([d.saved.value, d.failure.value]).toEqual([null, null])
  })

  it('offers the Restart only for a VM that can restart', async () => {
    fakeApi({})
    const d = await dialog('paused')
    expect(d.canRestart.value).toBe(false)
    d.vm.value = { name: 'work', state: 'running' }
    expect(d.canRestart.value).toBe(true)
  })

  it('each change its save may send counts: busy, its failure, and reset', async () => {
    // a secret's dialog sends setSecret or removeSecret
    const answers: (() => void)[] = []
    const api = fakeApi({
      'PUT /vms/work/secrets/TOKEN': OK({ vm: 'work', applies: 'next_start' }),
      'DELETE /vms/work/secrets/TOKEN': () => new Promise(resolve => { answers.push(() => resolve(REFUSED)) }),
    })
    const open = ref(true)
    let d!: { set: ReturnType<typeof useChange>, unset: ReturnType<typeof useChange> } & ReturnType<typeof useLaterChange<boolean>>
    const wrapper = await mountSuspended(defineComponent({
      setup() {
        const set = useChange('setSecret', { form: true })
        const unset = useChange('removeSecret', { form: true })
        d = { set, unset, ...useLaterChange<boolean>(() => ({ name: 'work', state: 'running' }), open, [set, unset]) }
        return () => h('div')
      },
    }))
    unmount = () => wrapper.unmount()
    const removing = d.save(() => d.unset.run({ vm: 'work', name: 'TOKEN' }), true, WORDS)
    await flushPromises()
    // the second change runs: the dialog is busy and sends nothing more
    expect([d.saving.value, d.busy.value]).toEqual([true, true])
    expect(await d.save(() => d.set.run({ vm: 'work', name: 'TOKEN', value: 'x' }), true, WORDS)).toBe(false)
    answers.shift()!()
    expect(await removing).toBe(false)
    expect((d.failure.value as ApiError).code).toBe('vm_paused')
    expect(sent(api)).toEqual([['DELETE', '/vms/work/secrets/TOKEN']])
    d.reset()
    expect([d.failure.value, d.saving.value]).toEqual([null, false])
  })

  it('sends nothing while a save or the Restart runs', async () => {
    const answers: (() => void)[] = []
    const later = (answer: unknown) => () => new Promise(resolve => { answers.push(() => resolve(answer)) })
    const api = fakeApi({ 'PUT /vms/work/memory': later(SAVED('next_restart')), 'POST /vms/work/restart': later(OK({ vm: 'work', state: 'running' })) })
    const d = await dialog()
    const saving = d.save()
    await flushPromises()
    expect([d.saving.value, d.restarting.value, d.busy.value]).toEqual([true, false, true])
    expect(await d.save(16384)).toBe(false)
    await d.restart()
    expect(sent(api)).toEqual([['PUT', '/vms/work/memory']])
    answers.shift()!()
    expect(await saving).toBe(true)

    const restarting = d.restart()
    await flushPromises()
    expect([d.saving.value, d.restarting.value, d.busy.value]).toEqual([false, true, true])
    expect(await d.save(16384)).toBe(false)
    await d.restart()
    expect(sent(api)).toEqual([['PUT', '/vms/work/memory'], ['POST', '/vms/work/restart']])
    answers.shift()!()
    await restarting
    expect([d.busy.value, d.open.value]).toEqual([false, false])
  })
})
