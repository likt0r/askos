// The dialogs of a list's entries (composables/useEntryDialog) without a list: one open at a
// time for one entry, a change that succeeds closes it with a toast, a refusal keeps it open
// with its failure, and no dialog closes while a change runs. Through the lists:
// allowlist.test.ts, watchlist.test.ts, web-tab.test.ts.
import { mountSuspended } from '@nuxt/test-utils/runtime'
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { defineComponent, h } from 'vue'
import type { Target } from '~/utils/access'
import { ApiError } from '~/utils/api'
import { fakeApi } from './fakes'
import { setUp, tearDown } from './vm-helpers'

const OK = { status: 200, body: {} }
const REFUSED = { status: 404, body: { error: { code: 'not_found', message: 'No such entry' } } }
const ENTRY: Target = { domain: 'exfil.example', regex: null }
const OTHER: Target = { domain: 'other.example', regex: null }

function toasts() {
  return useState<{ title?: string, color?: string, icon?: string }[]>('toasts').value
}

let unmount: (() => void) | null = null

/** A view with a note and a remove dialog, as the Watchlist has. */
async function list() {
  let dialogs!: ReturnType<typeof useDialogs>
  function useDialogs() {
    const changes = { note: useChange('setWatchNote', { form: true }), remove: useChange('watchRemove', { form: true }) }
    return { changes, ...useEntryDialog<'note' | 'remove', Target>(changes) }
  }
  const wrapper = await mountSuspended(defineComponent({
    setup() {
      dialogs = useDialogs()
      return () => h('div')
    },
  }))
  unmount = () => wrapper.unmount()
  const note = dialogs.dialogOpen('note')
  const remove = dialogs.dialogOpen('remove')
  return { ...dialogs, note, remove }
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

describe('a list\'s dialog for an entry', () => {
  it('opens one dialog at a time, for the entry it was opened for', async () => {
    fakeApi({})
    const d = await list()
    expect([d.note.value, d.remove.value, d.target.value]).toEqual([false, false, null])
    d.open('note', ENTRY)
    expect([d.note.value, d.remove.value, d.target.value]).toEqual([true, false, ENTRY])
    d.open('remove', OTHER)
    expect([d.note.value, d.remove.value, d.target.value]).toEqual([false, true, OTHER])
    d.remove.value = false
    expect(d.remove.value).toBe(false)
  })

  it('a change that succeeds: a toast in the view\'s words, and the dialog closes', async () => {
    const api = fakeApi({ 'PUT /watchlist/entries/exfil.example/note': OK })
    const d = await list()
    d.open('note', ENTRY)
    await d.done(d.changes.note.run({ target: ENTRY, note: 'seen once' }), 'Note saved')
    expect(api.calls.filter(c => c.method !== 'GET').map(c => [c.method, c.path, c.body])).toEqual([['PUT', '/watchlist/entries/exfil.example/note', { note: 'seen once' }]])
    expect(toasts().map(t => [t.title, t.color, t.icon])).toEqual([['Note saved', 'success', 'i-lucide-circle-check']])
    expect(d.note.value).toBe(false)
    expect(d.failure.value).toBeNull()
  })

  it('a refusal keeps the dialog open with its failure, until it is opened again', async () => {
    fakeApi({ 'DELETE /watchlist/entries/exfil.example': REFUSED })
    const d = await list()
    d.open('remove', ENTRY)
    await d.done(d.changes.remove.run(ENTRY), 'Removed')
    expect(toasts()).toEqual([])
    expect(d.remove.value).toBe(true)
    expect(d.failure.value).toBeInstanceOf(ApiError)
    expect((d.failure.value as ApiError).code).toBe('not_found')
    // the failure belongs to that try: another dialog, for any entry, starts without it
    d.open('note', OTHER)
    expect(d.failure.value).toBeNull()
  })

  it('no dialog closes while one of the list\'s changes runs', async () => {
    let answer!: () => void
    fakeApi({ 'DELETE /watchlist/entries/exfil.example': () => new Promise(resolve => { answer = () => resolve(OK) }) })
    const d = await list()
    d.open('remove', ENTRY)
    const result = d.done(d.changes.remove.run(ENTRY), 'Removed')
    await flushPromises()
    expect(d.busy.value).toBe(true)
    d.remove.value = false
    expect(d.remove.value).toBe(true)
    answer()
    await result
    expect(d.busy.value).toBe(false)
    expect(d.remove.value).toBe(false)
    expect(toasts().map(t => t.title)).toEqual(['Removed'])
  })
})
