// Settings (#22) and this browser's notifications (#21): all keys with label, value and
// default; what only the Host may change is not a field; checks before the request; one
// PATCH with the changed keys; the backend's problems at their field; notification
// preferences per browser.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { flushPromises } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { SETTING_GROUPS, SETTING_SPECS, settingProblem, settingValue, toSend, settingChanged } from '~/utils/settings'
import { resetNotificationsForTests } from '~/composables/useNotifications'
import { LANGUAGE_KEY } from '~/utils/language'
import { useSession } from '~/composables/useSession'
import { ok, openPage, useFreshApp } from './system-helpers'
import en from '../i18n/locales/en'

// Switching the whole Settings page to German re-renders every field and takes several seconds
// (3 to 6 on a VM, more on a slow CI runner): the German tests get more time than the default 5.
vi.setConfig({ testTimeout: 15_000 })

// as agentbox/settings.py describes them (German `allowed` and `applies_later` texts included)
const LATER = {
  builds_kept: 'ab dem naechsten Build',
  build_vm: 'ab dem naechsten Build',
  package_min_age_days: 'ab dem naechsten Build',
  orca_version: 'ab dem naechsten Build',
  playwright_version: 'ab dem naechsten Build',
  default_memory_mib: 'fuer neue VMs',
  default_data_disk_gib: 'fuer neue VMs',
  default_image: 'fuer neue VMs',
  default_container_image_cleanup: 'fuer neue VMs',
  default_container_image_cleanup_days: 'fuer neue VMs',
  temporary_entry_default: 'fuer neue befristete Freigaben',
  young_domain_days: 'beim naechsten Abruf der Listen',
  session_hours: 'bei der naechsten Anmeldung',
  default_language: 'ab der naechsten Anmeldung oder dem naechsten Laden des Leitstands',
} as Record<string, string>

const DEFAULTS: Record<string, string | number | boolean> = {
  maintenance_time: '02:00', reset_age_days: 7, auto_update: true, rebuild_day: 'sun', builds_kept: 3, build_vm: true,
  default_memory_mib: 26624, default_data_disk_gib: 300, default_image: 'base', default_container_image_cleanup: true, default_container_image_cleanup_days: 7, open_web_max_minutes: 240,
  hold_seconds: 30, alert_action: 'pause',
  temporary_entry_default: '1h', young_domain_days: 14, feed_interval_hours: 12, package_min_age_days: 2,
  orca_version: '', playwright_version: '', activity_retention_days: 90, session_hours: 12, default_language: 'browser',
}

function settingsBody(values: Record<string, string | number | boolean> = {}) {
  return {
    settings: Object.fromEntries(Object.entries(DEFAULTS).map(([key, def]) => {
      const value = values[key] ?? def
      return [key, { value, default: def, is_default: value === def, applies_later: LATER[key] ?? null, allowed: 'ganze Zahl von 1 bis 99' }]
    })),
  }
}

type Page = Awaited<ReturnType<typeof openPage>>['wrapper']
const field = (w: Page, key: string) => w.find(`[data-testid="setting"][data-key="${key}"]`)
const input = (w: Page, key: string) => w.find(`#setting-${key}`)
const save = (w: Page) => w.find('[data-testid="settings-save"]')
const patches = (calls: { method: string }[]) => calls.filter(c => c.method === 'PATCH') as { method: string, path: string, headers: Record<string, string>, body: unknown }[]
/** GET /settings so far (only the form asks; the language comes with GET /session). */
const reads = (calls: { method: string, path: string }[]) => calls.filter(c => c.method === 'GET' && c.path === '/settings').length

/** The tab of a Setting's group (the page shows one group at a time). */
const groupOf = (key: string) => SETTING_GROUPS.find(g => g.keys.includes(key))?.id ?? 'other'
/** Opens a tab, unless it is open. */
async function openTab(w: Page, id: string) {
  if (w.find(`[data-testid="tab-${id}"]`).attributes('data-active') !== 'true') {
    await w.find(`[data-testid="tab-${id}"]`).trigger('click')
    // the tab is in the address: switching is a navigation. The apps of earlier tests stay
    // mounted (system-helpers) and follow it too, so late in the file and under load it takes
    // longer than waitFor's default second
    await vi.waitFor(() => expect(w.find(`[data-testid="tab-${id}"]`).attributes('data-active')).toBe('true'), { timeout: 4000 })
    await flushPromises()
  }
}
/** Opens the tab of a Setting. */
const show = (w: Page, key: string) => openTab(w, groupOf(key))

/** Types into a field (in its tab) and waits for the page. */
async function type(w: Page, key: string, text: string) {
  await show(w, key)
  await input(w, key).setValue(text)
  await flushPromises()
}

const changedBody = { changed: {}, applies_later: {}, regenerated: null }

describe('settings (units)', () => {
  const doc = readFileSync(resolve(process.cwd(), '../../docs/control-room-api.md'), 'utf8')
  const section = doc.slice(doc.indexOf('Settings keys the Control Room may change'), doc.indexOf('## Live events'))
  const listed = [...section.slice(0, section.indexOf('The password')).matchAll(/`([a-z_]+)`/g)].map(m => m[1]!)

  it('knows the keys of docs/control-room-api.md, no more and no fewer', () => {
    expect(listed.length).toBe(23)
    expect([...listed].sort()).toEqual(Object.keys(SETTING_SPECS).sort())
    expect(Object.keys(SETTING_SPECS).sort()).toEqual(Object.keys(DEFAULTS).sort())
  })

  it('has a label and help for each key, and a note for those that apply later', () => {
    for (const key of Object.keys(SETTING_SPECS)) {
      expect(en.settings.fields[key as keyof typeof en.settings.fields], key).toBeTruthy()
    }
    expect(Object.keys(en.settings.later).sort()).toEqual(Object.keys(LATER).sort())
  })

  it('judges what is typed like the backend', () => {
    expect(settingProblem('reset_age_days', '7')).toBeNull()
    expect(settingProblem('reset_age_days', '0')).toEqual({ code: 'int', min: 1, max: 365 })
    expect(settingProblem('reset_age_days', '366')).toEqual({ code: 'int', min: 1, max: 365 })
    expect(settingProblem('reset_age_days', '1.5')).toEqual({ code: 'int', min: 1, max: 365 })
    expect(settingProblem('reset_age_days', '-3')).toEqual({ code: 'int', min: 1, max: 365 })
    expect(settingProblem('reset_age_days', '')).toEqual({ code: 'empty' })
    expect(settingProblem('default_memory_mib', '1023')).toEqual({ code: 'int', min: 1024, max: 1048576 })
    expect(settingProblem('maintenance_time', '23:59')).toBeNull()
    expect(settingProblem('maintenance_time', '24:00')).toEqual({ code: 'time' })
    expect(settingProblem('maintenance_time', '4:00')).toEqual({ code: 'time' })
    // the keys of before the Maintenance window (#49) are gone
    expect(SETTING_SPECS).not.toHaveProperty('reset_time')
    expect(SETTING_SPECS).not.toHaveProperty('rebuild_time')
    expect(settingProblem('rebuild_day', 'sun')).toBeNull()
    expect(settingProblem('rebuild_day', 'sunday')?.code).toBe('choice')
    expect(settingProblem('young_domain_days', '21')).toBeNull()
    expect(settingProblem('young_domain_days', '10')?.code).toBe('choice')
    expect(settingProblem('default_image', 'base-2')).toBeNull()
    expect(settingProblem('default_image', 'Base')).toEqual({ code: 'name' })
    expect(settingProblem('default_image', '-base')).toEqual({ code: 'name' })
    expect(settingProblem('default_image', 'a'.repeat(33))).toEqual({ code: 'name' })
    expect(settingProblem('default_image', 'a'.repeat(32))).toBeNull()
    expect(settingProblem('some_new_key', 'anything')).toBeNull()
    // hold_seconds (#39): 0 refuses at once, up to 120 s
    for (const ok of ['0', '30', '120']) expect(settingProblem('hold_seconds', ok), ok).toBeNull()
    for (const bad of ['-1', '121', '1.5']) expect(settingProblem('hold_seconds', bad), bad).toEqual({ code: 'int', min: 0, max: 120 })
    expect(SETTING_GROUPS.find(g => g.id === 'access')!.keys).toContain('hold_seconds')
    for (const lang of ['browser', 'en', 'de']) expect(settingProblem('default_language', lang)).toBeNull()
    expect(settingProblem('default_language', 'fr')).toEqual({ code: 'choice', options: 'browser, en, de' })
    expect(settingProblem('default_container_image_cleanup_days', '366')).toEqual({ code: 'int', min: 1, max: 365 })
    expect(settingProblem('default_container_image_cleanup', 'true')).toBeNull()
    expect(settingValue('default_container_image_cleanup', 'false')).toBe(false)
    // orca_version: empty is automatic, else a version as agentbox/settings.py takes it
    for (const ok of ['', ' ', '1.4.250', '0.0.0', ' 1.4.250 ']) expect(settingProblem('orca_version', ok), ok).toBeNull()
    for (const bad of ['1.4', 'v1.4.250', '1.4.250-rc.0', '01.4.250', 'latest', '1.4.250;true']) {
      expect(settingProblem('orca_version', bad), bad).toEqual({ code: 'version' })
    }
    // playwright_version: the same
    for (const ok of ['', ' ', '1.65.1', ' 1.65.1 ']) expect(settingProblem('playwright_version', ok), ok).toBeNull()
    for (const bad of ['1.65', 'v1.65.1', '1.66.0-alpha-2026-11-18', '^1.65.1', 'latest', '1.65.1;true']) {
      expect(settingProblem('playwright_version', bad), bad).toEqual({ code: 'version' })
    }
  })

  it('sends numbers as numbers, text as text, and `default` for the default', () => {
    const info = (def: string | number, value: string | number = def) => ({ value, default: def, is_default: value === def, applies_later: null, allowed: '' })
    expect(settingValue('reset_age_days', ' 9 ')).toBe(9)
    expect(settingValue('young_domain_days', '21')).toBe(21)
    expect(settingValue('maintenance_time', '05:30')).toBe('05:30')
    expect(toSend('reset_age_days', '9', info(7))).toBe(9)
    expect(toSend('reset_age_days', '7', info(7, 9))).toBe('default')
    expect(toSend('reset_age_days', '007', info(7, 9))).toBe('default')
    expect(toSend('young_domain_days', '14', info(14, 21))).toBe('default')
    expect(toSend('maintenance_time', '02:00', info('02:00', '05:30'))).toBe('default')
    expect(toSend('default_image', 'work', info('base'))).toBe('work')
    expect(toSend('default_language', 'browser', info('browser', 'de'))).toBe('default')
    expect(toSend('default_language', 'en', info('browser'))).toBe('en')
    expect(toSend('orca_version', '1.4.250', info(''))).toBe('1.4.250')
    expect(toSend('orca_version', ' ', info('', '1.4.250'))).toBe('default')
    expect(toSend('playwright_version', '1.65.1', info(''))).toBe('1.65.1')
    expect(toSend('playwright_version', '', info('', '1.65.1'))).toBe('default')
    // auto_update: true and false as booleans
    expect(settingValue('auto_update', 'false')).toBe(false)
    expect(toSend('auto_update', 'false', { ...info('x'), value: true, default: true })).toBe(false)
    expect(toSend('auto_update', 'true', { ...info('x'), value: false, default: true })).toBe('default')
    expect(settingChanged('auto_update', 'true', { ...info('x'), value: true, default: true })).toBe(false)
    expect(settingProblem('auto_update', 'maybe')?.code).toBe('choice')
  })

  it('does not count a differently written number as a change', () => {
    const info = { value: 7, default: 7, is_default: true, applies_later: null, allowed: '' }
    expect(settingChanged('reset_age_days', '7', info)).toBe(false)
    expect(settingChanged('reset_age_days', ' 007 ', info)).toBe(false)
    expect(settingChanged('reset_age_days', '8', info)).toBe(true)
    expect(settingChanged('reset_age_days', '', info)).toBe(true)
  })
})

describe('Settings page', () => {
  useFreshApp()

  it('shows all 23 settings with label, current value and default, and when a change applies', async () => {
    const { wrapper } = await openPage('/settings', {
      'GET /settings': ok(settingsBody({ reset_age_days: 14, rebuild_day: 'fri', temporary_entry_default: '8h', young_domain_days: 28, default_language: 'en' })),
    })
    // each tab shows the settings of its group, in its order, and the note of those that apply later
    const later: Record<string, ReturnType<typeof field>> = {}
    const shownKeys: string[] = []
    for (const group of SETTING_GROUPS) {
      await openTab(wrapper, group.id)
      const rows = wrapper.findAll('[data-testid="setting"]')
      expect(rows.map(r => r.attributes('data-key')), group.id).toEqual(group.keys)
      for (const r of rows) later[r.attributes('data-key')!] = r.find('[data-testid="setting-later"]')
      shownKeys.push(...rows.map(r => r.attributes('data-key')!))
    }
    expect(new Set(shownKeys)).toEqual(new Set(Object.keys(DEFAULTS)))
    expect(shownKeys).toHaveLength(23)
    expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(false)

    await show(wrapper, 'reset_age_days')
    const age = field(wrapper, 'reset_age_days')
    expect(age.text()).toContain('Reset age')
    expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('14')
    expect(age.find('[data-testid="setting-default"]').text()).toBe('Default: 7')
    // a value that is not the default can go back to it; one that is, cannot
    expect(age.find('[data-testid="setting-restore"]').exists()).toBe(true)
    expect(field(wrapper, 'maintenance_time').find('[data-testid="setting-restore"]').exists()).toBe(false)
    // one time of day for the whole Maintenance window, first among Resets and Builds
    expect(field(wrapper, 'maintenance_time').text()).toContain('Maintenance window')
    expect(field(wrapper, 'maintenance_time').find('[data-testid="setting-default"]').text()).toBe('Default: 02:00')
    expect(wrapper.findAll('[data-testid="setting"]')[0]!.attributes('data-key')).toBe('maintenance_time')

    // choices show the translated option, also as the default
    expect((input(wrapper, 'rebuild_day').element as HTMLSelectElement).value).toBe('fri')
    expect(field(wrapper, 'rebuild_day').text()).toContain('Rebuild day')
    expect(field(wrapper, 'rebuild_day').find('[data-testid="setting-default"]').text()).toBe('Default: Sunday')
    await show(wrapper, 'temporary_entry_default')
    expect(field(wrapper, 'temporary_entry_default').find('[data-testid="setting-default"]').text()).toBe('Default: 1 hour')
    expect((input(wrapper, 'young_domain_days').element as HTMLSelectElement).value).toBe('28')
    expect(field(wrapper, 'young_domain_days').find('[data-testid="setting-default"]').text()).toBe('Default: 14 days')
    await show(wrapper, 'default_language')
    // the default language: `browser` by default, en and de by their names
    const language = input(wrapper, 'default_language').element as HTMLSelectElement
    expect(language.value).toBe('en')
    expect(field(wrapper, 'default_language').findAll('option').map(o => [o.attributes('value'), o.text()])).toEqual([['browser', 'Browser language'], ['en', 'English'], ['de', 'Deutsch']])
    expect(field(wrapper, 'default_language').find('[data-testid="setting-default"]').text()).toBe('Default: Browser language')
    expect(field(wrapper, 'default_language').find('[data-testid="setting-restore"]').exists()).toBe(true)
    await show(wrapper, 'default_memory_mib')
    expect(field(wrapper, 'default_memory_mib').find('[data-testid="setting-default"]').text()).toBe('Default: 26624 MiB')
    expect(field(wrapper, 'default_data_disk_gib').find('[data-testid="setting-default"]').text()).toBe('Default: 300 GiB')
    await show(wrapper, 'alert_action')
    // alert_action (#11): pause by default, a choice of pausing the VM and nothing
    expect((input(wrapper, 'alert_action').element as HTMLSelectElement).value).toBe('pause')
    expect(field(wrapper, 'alert_action').findAll('option').map(o => [o.attributes('value'), o.text()])).toEqual([['pause', 'Pause the VM'], ['none', 'Nothing']])
    expect(field(wrapper, 'alert_action').find('[data-testid="setting-default"]').text()).toBe('Default: Pause the VM')
    expect(field(wrapper, 'alert_action').text()).toContain('On an Alert with a strong Signal')
    expect(field(wrapper, 'alert_action').text()).toContain('Weak Signals')
    await show(wrapper, 'auto_update')
    // auto_update: on by default, a choice of On and Off
    expect((input(wrapper, 'auto_update').element as HTMLSelectElement).value).toBe('true')
    expect(field(wrapper, 'auto_update').findAll('option').map(o => [o.attributes('value'), o.text()])).toEqual([['true', 'On'], ['false', 'Off']])
    expect(field(wrapper, 'auto_update').find('[data-testid="setting-default"]').text()).toBe('Default: On')
    expect(field(wrapper, 'auto_update').text()).toContain('Automatic updates')
    await show(wrapper, 'default_memory_mib')
    // the Container image cleanup of new VMs: a choice of On and Off, and the days
    expect(field(wrapper, 'default_container_image_cleanup').findAll('option').map(o => [o.attributes('value'), o.text()])).toEqual([['true', 'On'], ['false', 'Off']])
    expect(field(wrapper, 'default_container_image_cleanup').text()).toContain('Container image cleanup of new VMs')
    expect(field(wrapper, 'default_container_image_cleanup_days').find('[data-testid="setting-default"]').text()).toBe('Default: 7')
    await show(wrapper, 'orca_version')
    // orca_version: empty is automatic, also as the default
    expect((input(wrapper, 'orca_version').element as HTMLInputElement).value).toBe('')
    expect(input(wrapper, 'orca_version').attributes('placeholder')).toBe('automatic')
    expect(field(wrapper, 'orca_version').find('[data-testid="setting-default"]').text()).toBe('Default: automatic')
    expect(field(wrapper, 'orca_version').text()).toContain('Orca version')
    // playwright_version: likewise
    expect((input(wrapper, 'playwright_version').element as HTMLInputElement).value).toBe('')
    expect(input(wrapper, 'playwright_version').attributes('placeholder')).toBe('automatic')
    expect(field(wrapper, 'playwright_version').find('[data-testid="setting-default"]').text()).toBe('Default: automatic')
    expect(field(wrapper, 'playwright_version').text()).toContain('Playwright version')

    // exactly the settings the backend says apply later show the note, in English
    for (const key of Object.keys(DEFAULTS)) expect(later[key]!.exists(), key).toBe(key in LATER)
    expect(later.builds_kept!.text()).toBe('Applies from the next Build.')
    expect(later.default_image!.text()).toBe('Applies to new VMs only.')
    expect(later.session_hours!.text()).toBe('Applies from the next sign-in.')
    const text = wrapper.find('[data-testid="settings-page"]').text()
    for (const german of Object.values(LATER)) expect(text).not.toContain(german)
    expect(text).not.toContain('ganze Zahl')
  })

  describe('tabs', () => {
    const tabs = (w: Page) => w.findAll('[role="tab"]').map(t => t.attributes('data-testid')!.replace('tab-', ''))
    const mark = (w: Page, id: string) => w.find(`[data-testid="tab-${id}-mark"]`)
    const panelOf = (w: Page, id: string) => w.find(`[role="tabpanel"][aria-labelledby="tab-${id}"]`)

    it('has one tab per group in the groups\' order, then Notifications, and opens the first', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      expect(tabs(wrapper)).toEqual(['schedule', 'newVms', 'access', 'controlRoom', 'notifications'])
      expect(wrapper.findAll('[role="tab"]').map(t => t.text())).toEqual(['Resets and Builds', 'New VMs', 'Allowlist and detection', 'Control Room', 'Notifications'])
      expect(wrapper.find('[data-testid="tab-schedule"]').attributes('data-active')).toBe('true')
      expect(wrapper.find('[role="tablist"]').attributes('aria-label')).toBe('Settings sections')
      // a card does not repeat the tab's label as its heading
      expect(panelOf(wrapper, 'schedule').find('h2').exists()).toBe(false)
      expect(panelOf(wrapper, 'schedule').findAll('[data-testid="setting"]').map(r => r.attributes('data-key'))).toEqual(SETTING_GROUPS[0]!.keys)
      expect(wrapper.find('[data-testid="notification-prefs"]').exists()).toBe(false)
    })

    it('opens the tab named in the address', async () => {
      const { wrapper } = await openPage('/settings?tab=access', { 'GET /settings': ok(settingsBody()) })
      expect(wrapper.find('[data-testid="tab-access"]').attributes('data-active')).toBe('true')
      expect(wrapper.findAll('[data-testid="setting"]').map(r => r.attributes('data-key'))).toEqual(SETTING_GROUPS[2]!.keys)
      await openTab(wrapper, 'notifications')
      expect(useRouter().currentRoute.value.query.tab).toBe('notifications')
      expect(wrapper.find('[data-testid="notification-prefs"]').exists()).toBe(true)
      expect(wrapper.findAll('[data-testid="setting"]')).toHaveLength(0)
    })

    it('keeps the draft across tabs and saves the changes of every tab with one Save', async () => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody()), 'PATCH /settings': ok(changedBody) })
      await type(wrapper, 'reset_age_days', '9')
      await type(wrapper, 'default_image', 'work')
      await type(wrapper, 'hold_seconds', '60')
      await openTab(wrapper, 'schedule')
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
      await openTab(wrapper, 'newVms')
      expect((input(wrapper, 'default_image').element as HTMLInputElement).value).toBe('work')
      // one count for all tabs, whichever is open
      expect(save(wrapper).text()).toBe('Save 3 changes')
      await openTab(wrapper, 'notifications')
      expect(save(wrapper).text()).toBe('Save 3 changes')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(1)
      expect(patches(api.calls)[0]!.body).toEqual({ reset_age_days: 9, default_image: 'work', hold_seconds: 60 })
    })

    it('puts Save and Discard into the top bar while something is changed, and takes them away after', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      expect(wrapper.find('#page-bar-actions [data-testid="settings-save"]').exists()).toBe(false)
      await type(wrapper, 'reset_age_days', '9')
      expect(wrapper.find('#page-bar-actions [data-testid="settings-save"]').text()).toBe('Save 1 change')
      expect(wrapper.find('#page-bar-actions [data-testid="settings-discard"]').attributes('aria-label')).toBe('Discard changes')
      // nothing sticks to the foot of the page any more
      expect(wrapper.find('[data-testid="settings-actions"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-form"] [data-testid="settings-save"]').exists()).toBe(false)
      await wrapper.find('[data-testid="settings-discard"]').trigger('click')
      await flushPromises()
      expect(save(wrapper).exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-discard"]').exists()).toBe(false)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('7')
    })

    it('marks a tab holding an unsaved change, and a tab holding a field with a problem (the problem wins)', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()), 'PATCH /settings': ok(changedBody) })
      for (const id of ['schedule', 'newVms', 'access', 'controlRoom', 'notifications']) expect(mark(wrapper, id).exists(), id).toBe(false)
      await type(wrapper, 'default_image', 'work')
      await type(wrapper, 'session_hours', '0')
      await openTab(wrapper, 'schedule')
      expect(mark(wrapper, 'newVms').exists()).toBe(true)
      expect(mark(wrapper, 'newVms').attributes('aria-label')).toBe('Unsaved change')
      expect(mark(wrapper, 'newVms').classes()).toContain('bg-warning')
      expect(mark(wrapper, 'controlRoom').attributes('aria-label')).toBe('Unsaved change')
      expect(mark(wrapper, 'schedule').exists()).toBe(false)
      expect(mark(wrapper, 'access').exists()).toBe(false)
      expect(mark(wrapper, 'notifications').exists()).toBe(false)

      // Save finds the bad value: that tab is marked as a problem, the other stays a change
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(mark(wrapper, 'controlRoom').attributes('aria-label')).toBe('Entry with a problem')
      expect(mark(wrapper, 'controlRoom').classes()).toContain('bg-error')
      expect(mark(wrapper, 'newVms').attributes('aria-label')).toBe('Unsaved change')

      // corrected: the mark is a change again; discarded: none
      await type(wrapper, 'session_hours', '8')
      expect(mark(wrapper, 'controlRoom').attributes('aria-label')).toBe('Unsaved change')
      await wrapper.find('[data-testid="settings-discard"]').trigger('click')
      await flushPromises()
      expect(wrapper.findAll('[data-testid$="-mark"]')).toHaveLength(0)
    })

    it('says the marks in German', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      await useNuxtApp().$i18n.setLocale('de')
      await flushPromises()
      await type(wrapper, 'default_image', 'work')
      await openTab(wrapper, 'schedule')
      expect(mark(wrapper, 'newVms').attributes('aria-label')).toBe('Ungespeicherte Änderung')
      await type(wrapper, 'default_image', 'Work')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(mark(wrapper, 'newVms').attributes('aria-label')).toBe('Eingabe mit Fehler')
    })

    it('keeps the notices above every tab', async () => {
      let stored = settingsBody()
      const { wrapper, es } = await openPage('/settings', {
        'GET /settings': () => ok(stored),
        'PATCH /settings': () => { stored = settingsBody({ reset_age_days: 9 }); return ok({ changed: { reset_age_days: { from: 7, to: 9 } }, applies_later: {}, regenerated: null }) },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      const above = (w: Page, id: string) => {
        const notice = w.find(`[data-testid="${id}"]`)
        const tabsRow = w.find('[data-testid="page-tabs"]')
        // the notice comes before the tab row in the document
        return notice.exists() && !!(notice.element.compareDocumentPosition(tabsRow.element) & Node.DOCUMENT_POSITION_FOLLOWING)
      }
      for (const id of ['schedule', 'controlRoom', 'notifications']) {
        await openTab(wrapper, id)
        expect(above(wrapper, 'settings-saved'), id).toBe(true)
      }
      // a problem count and a change from elsewhere too
      await type(wrapper, 'session_hours', '0')
      await save(wrapper).trigger('click')
      await flushPromises()
      await openTab(wrapper, 'notifications')
      expect(above(wrapper, 'settings-problems')).toBe(true)
      await type(wrapper, 'session_hours', '8')
      stored = settingsBody({ reset_age_days: 9, builds_kept: 5 })
      es.emit('activity', { time: '2026-11-03T12:00:00Z', vm: null, actor: 'root', kind: 'settings', action: 'set-settings', code: 'set-settings', outcome: 'ok', description: '' })
      await vi.waitFor(() => expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(true))
      await openTab(wrapper, 'access')
      expect(above(wrapper, 'settings-changed-elsewhere')).toBe(true)
    })

    it('says what only the Host changes below the settings, not in Notifications', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      const note = () => wrapper.find('[data-testid="settings-host-only"]')
      for (const id of ['schedule', 'newVms', 'access', 'controlRoom']) {
        await openTab(wrapper, id)
        expect(note().exists(), id).toBe(true)
        expect(panelOf(wrapper, id).element.compareDocumentPosition(note().element) & Node.DOCUMENT_POSITION_FOLLOWING, id).toBeTruthy()
      }
      await openTab(wrapper, 'notifications')
      expect(note().exists()).toBe(false)
    })
  })

  it('does not offer the password, the home network or the ports, and says why', async () => {
    const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
    const form = wrapper.find('[data-testid="settings-form"]')
    for (const el of form.findAll('input, select, textarea')) {
      expect(`${el.attributes('name') ?? ''} ${el.attributes('id') ?? ''}`).not.toMatch(/password|network|port/i)
      expect(el.attributes('type')).not.toBe('password')
    }
    expect(form.findAll('input[type="password"]')).toHaveLength(0)
    expect(form.find('[data-testid="settings-host-only"]').text()).toContain('password, the home network and the ports can only be changed on the Host')
  })

  it('shows a load error', async () => {
    const { wrapper, api } = await openPage('/settings', {
      'GET /settings': { status: 502, body: { error: { code: 'agentbox_failed', message: 'agentbox failed' } } },
    })
    expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="setting"]')).toHaveLength(0)
    // only the form asks, and it does not ask again by itself
    expect(api.calls.filter(c => c.path === '/settings')).toHaveLength(1)
  })

  it('shows no Save button until something changed', async () => {
    const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
    expect(save(wrapper).exists()).toBe(false)
    await type(wrapper, 'reset_age_days', '9')
    expect(save(wrapper).exists()).toBe(true)
    expect(field(wrapper, 'reset_age_days').attributes('data-changed')).toBe('true')
    await type(wrapper, 'reset_age_days', '7')
    expect(save(wrapper).exists()).toBe(false)
  })

  describe('checks before the request', () => {
    const cases: [string, string, string][] = [
      ['reset_age_days', '0', 'A whole number from 1 to 365.'],
      ['reset_age_days', '366', 'A whole number from 1 to 365.'],
      ['builds_kept', 'abc', 'A whole number from 1 to 20.'],
      ['default_memory_mib', '512', 'A whole number from 1024 to 1048576.'],
      ['session_hours', '1.5', 'A whole number from 1 to 168.'],
      ['reset_age_days', '', 'Enter a value.'],
      ['default_image', 'My Image', 'An Image name: lowercase letters, digits and hyphens, up to 32 characters.'],
    ]
    it.each(cases)('%s = "%s" is not sent and shows its message at the field', async (key, text, message) => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      await type(wrapper, key, text)
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(0)
      expect(field(wrapper, key).find('[data-testid="setting-error"]').text()).toBe(message)
      expect(input(wrapper, key).attributes('aria-invalid')).toBe('true')
      // only that field is marked
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(1)
      expect(wrapper.find('[data-testid="settings-problems"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="settings-saved"]').exists()).toBe(false)
    })

    it('checks a time as HH:MM and a choice against its options', async () => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      await type(wrapper, 'maintenance_time', '25:00')
      const select = input(wrapper, 'rebuild_day')
      ;(select.element as HTMLSelectElement).insertAdjacentHTML('beforeend', '<option value="xyz">xyz</option>')
      await select.setValue('xyz')
      await flushPromises()
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(0)
      expect(field(wrapper, 'rebuild_day').find('[data-testid="setting-error"]').text()).toContain('One of: Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday.')
      expect(field(wrapper, 'maintenance_time').find('[data-testid="setting-error"]').exists()).toBe(true)
    })

    it('clears the message of a field when it is edited again', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      await type(wrapper, 'reset_age_days', '0')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(1)
      await type(wrapper, 'reset_age_days', '5')
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(0)
    })
  })

  describe('saving', () => {
    it('sends PATCH /settings with X-Agentbox: 1 and only the changed keys, numbers as numbers', async () => {
      let stored = settingsBody()
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': () => ok(stored),
        'PATCH /settings': () => {
          stored = settingsBody({ reset_age_days: 14, rebuild_day: 'fri', default_image: 'work' })
          return ok({ changed: { reset_age_days: { from: 7, to: 14 }, rebuild_day: { from: 'sun', to: 'fri' }, default_image: { from: 'base', to: 'work' } }, applies_later: { default_image: 'fuer neue VMs' }, regenerated: null })
        },
      })
      const loaded = reads(api.calls)
      await type(wrapper, 'reset_age_days', '14')
      await type(wrapper, 'rebuild_day', 'fri')
      await type(wrapper, 'default_image', 'work')
      expect(save(wrapper).text()).toBe('Save 3 changes')
      await save(wrapper).trigger('click')
      await flushPromises()

      const sent = patches(api.calls)
      expect(sent).toHaveLength(1)
      expect(sent[0]!.path).toBe('/settings')
      expect(sent[0]!.headers['x-agentbox']).toBe('1')
      expect(sent[0]!.body).toEqual({ reset_age_days: 14, rebuild_day: 'fri', default_image: 'work' })

      // the form reloaded and shows what is stored now
      expect(reads(api.calls)).toBe(loaded + 1)
      await show(wrapper, 'reset_age_days')
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('14')
      expect((input(wrapper, 'rebuild_day').element as HTMLSelectElement).value).toBe('fri')
      expect(save(wrapper).exists()).toBe(false)
      const note = wrapper.find('[data-testid="settings-saved"]')
      expect(note.text()).toContain('Saved 3 settings.')
      // only a setting that applies later says so
      const items = note.findAll('li').map(li => li.text())
      expect(items).toEqual(['Reset age', 'Rebuild day', 'Image of new VMs — applies later'])
    })

    it('says "1 setting" and "Save 1 change" in the singular', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': ok({ changed: { reset_age_days: { from: 7, to: 9 } }, applies_later: {}, regenerated: null }),
      })
      await type(wrapper, 'reset_age_days', '9')
      expect(save(wrapper).text()).toBe('Save 1 change')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-saved"]').text()).toContain('Saved 1 setting.')
      expect(wrapper.find('[data-testid="settings-saved"]').text()).not.toContain('settings.')
    })

    it('sends "default" for a value equal to the default', async () => {
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': ok(settingsBody({ reset_age_days: 14, young_domain_days: 28, maintenance_time: '05:30', default_image: 'work' })),
        'PATCH /settings': ok(changedBody),
      })
      await type(wrapper, 'reset_age_days', '7')
      await type(wrapper, 'young_domain_days', '14')
      await type(wrapper, 'maintenance_time', '02:00')
      await type(wrapper, 'default_image', 'base')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)[0]!.body).toEqual({ reset_age_days: 'default', young_domain_days: 'default', maintenance_time: 'default', default_image: 'default' })
    })

    it('sends a choice with numbers as a number', async () => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody()), 'PATCH /settings': ok(changedBody) })
      await type(wrapper, 'young_domain_days', '21')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)[0]!.body).toEqual({ young_domain_days: 21 })
    })

    it('switches automatic updates off with a boolean', async () => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody()), 'PATCH /settings': ok(changedBody) })
      await type(wrapper, 'auto_update', 'false')
      expect(field(wrapper, 'auto_update').attributes('data-changed')).toBe('true')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)[0]!.body).toEqual({ auto_update: false })
    })

    it('offers build VMs on but never off (ADR 0025), and says how root turns them off', async () => {
      // on: Off is not offered, and the note names the command on the Host
      const on = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      const options = field(on.wrapper, 'build_vm').findAll('option')
      expect(options.map(o => [o.attributes('value'), o.text(), o.attributes('disabled') !== undefined]))
        .toEqual([['true', 'On', false], ['false', 'Off', true]])
      expect(field(on.wrapper, 'build_vm').text()).toContain('Build VMs')
      expect(field(on.wrapper, 'build_vm').find('[data-testid="setting-cli-only"]').text())
        .toBe('Turning it off is only possible on the Host: sudo agentbox set-settings build_vm=false')
      expect(field(on.wrapper, 'build_vm').find('[data-testid="setting-later"]').text()).toBe('Applies from the next Build.')
    })

    it('renders a choice Setting as one select, and build VMs on as the select plus the CLI-only note', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()) })
      const auto = field(wrapper, 'auto_update').findAll('[data-testid="setting-input"]')
      expect(auto.length).toBe(1)
      expect(auto[0]!.element.tagName).toBe('SELECT')
      expect(field(wrapper, 'auto_update').find('[data-testid="setting-cli-only"]').exists()).toBe(false)
      const vm = field(wrapper, 'build_vm')
      expect(vm.findAll('[data-testid="setting-input"]').length).toBe(1)
      expect(vm.find('select').exists()).toBe(true)
      expect(vm.find('input').exists()).toBe(false)
      expect(vm.find('[data-testid="setting-cli-only"]').exists()).toBe(true)
      expect(field(wrapper, 'reset_age_days').find('input[data-testid="setting-input"]').exists()).toBe(true)
      expect(field(wrapper, 'reset_age_days').find('select').exists()).toBe(false)
    })

    it('turns build VMs on again once root turned them off', async () => {
      // shown as Off, and turned on (`default`, as on is the default)
      const off = await openPage('/settings', { 'GET /settings': ok(settingsBody({ build_vm: false })), 'PATCH /settings': ok(changedBody) })
      expect((input(off.wrapper, 'build_vm').element as HTMLSelectElement).value).toBe('false')
      expect(field(off.wrapper, 'build_vm').find('[data-testid="setting-cli-only"]').exists()).toBe(false)
      await type(off.wrapper, 'build_vm', 'true')
      await save(off.wrapper).trigger('click')
      await flushPromises()
      expect(patches(off.api.calls)[0]!.body).toEqual({ build_vm: 'default' })
    })

    it('shows the refusal to turn build VMs off at their field', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody({ build_vm: false })),
        'PATCH /settings': { status: 409, body: { error: { code: 'setting_cli_only', message: 'Only root on the CLI at the Host can turn this Setting off', field: 'build_vm' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(field(wrapper, 'build_vm').find('[data-testid="setting-error"]').text()).toContain('Only root on the Host can turn this off')
    })

    describe('the default language', () => {
      /** The Settings page where saving default_language changes it from `from` to `to`. */
      async function savingLanguage(from: string, to: string) {
        let stored = settingsBody({ default_language: from })
        const page = await openPage('/settings', {
          'GET /settings': () => ok(stored),
          'PATCH /settings': () => {
            stored = settingsBody({ default_language: to })
            return ok({ changed: { default_language: { from, to } }, applies_later: { default_language: LATER.default_language }, regenerated: null })
          },
        })
        await type(page.wrapper, 'default_language', to)
        await save(page.wrapper).trigger('click')
        await flushPromises()
        return page
      }

      const notes = (w: Page) => w.find('[data-testid="settings-saved"]').findAll('li').map(li => li.text())

      it('applies at once in this browser when no language was chosen here', async () => {
        const { api, wrapper } = await savingLanguage('browser', 'de')
        expect(patches(api.calls)[0]!.body).toEqual({ default_language: 'de' })
        expect(useNuxtApp().$i18n.locale.value).toBe('de')
        expect(localStorage.getItem(LANGUAGE_KEY)).toBeNull()      // still a default, not a choice
        expect(notes(wrapper)).toEqual(['Standardsprache'])          // not "gilt später": it did here
        expect(useSession().state.defaultLanguage).toBe('de')        // Automatic and the next page use it
      })

      it('goes back to the browser\'s language when it is `browser` again', async () => {
        await useNuxtApp().$i18n.setLocale('de')     // as default_language `de` showed it
        const { api } = await savingLanguage('de', 'browser')
        expect(patches(api.calls)[0]!.body).toEqual({ default_language: 'default' })
        expect(useNuxtApp().$i18n.locale.value).toBe('en')        // happy-dom's browser: en-US
        expect(useSession().state.defaultLanguage).toBe('browser')
      })

      it('leaves a language chosen in this browser', async () => {
        localStorage.setItem(LANGUAGE_KEY, 'en')
        const { wrapper } = await savingLanguage('browser', 'de')
        expect(useNuxtApp().$i18n.locale.value).toBe('en')
        expect(localStorage.getItem(LANGUAGE_KEY)).toBe('en')
        expect(notes(wrapper)).toEqual(['Default language — applies later'])
      })

      it('changes nothing when saving fails', async () => {
        const { wrapper } = await openPage('/settings', {
          'GET /settings': ok(settingsBody()),
          'PATCH /settings': { status: 502, body: { error: { code: 'agentbox_failed', message: 'x' } } },
        })
        await type(wrapper, 'default_language', 'de')
        await save(wrapper).trigger('click')
        await flushPromises()
        expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(true)
        expect(useNuxtApp().$i18n.locale.value).toBe('en')
      })
    })

    it('says nothing changed when the backend changed nothing', async () => {
      const { wrapper } = await openPage('/settings', { 'GET /settings': ok(settingsBody()), 'PATCH /settings': ok(changedBody) })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-saved"]').text()).toBe('Nothing changed.')
    })

    it('does not send a second request while one is running', async () => {
      let release: (v: unknown) => void = () => {}
      const gate = new Promise(r => (release = r))
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': ok(changedBody),
      })
      const original = globalThis.fetch
      vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
        if (init?.method === 'PATCH') await gate
        return original(input, init)
      }))
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await save(wrapper).trigger('click')
      release(null)
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(1)
    })
  })

  describe('follows the Activity', () => {
    const entry = { time: '2026-11-03T12:00:00Z', vm: null, actor: 'root', kind: 'settings', action: 'set-settings', code: 'set-settings', outcome: 'ok', description: '' }
    const wait = (check: () => void) => vi.waitFor(check, { timeout: 3000, interval: 20 })

    async function open() {
      let current = settingsBody()
      const opened = await openPage('/settings', { 'GET /settings': () => ok(current), 'PATCH /settings': ok(changedBody) })
      return { ...opened, change: (values: Record<string, string | number | boolean>) => { current = settingsBody(values) } }
    }

    it('loads the new values when the Settings changed elsewhere', async () => {
      const { wrapper, api, es, change } = await open()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('7')
      change({ reset_age_days: 30 })
      es.emit('activity', entry)
      await wait(() => expect(reads(api.calls)).toBe(2))
      await flushPromises()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('30')
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
    })

    it('keeps what is typed, says so, and loads after discard', async () => {
      const { wrapper, api, es, change } = await open()
      await type(wrapper, 'reset_age_days', '9')
      change({ reset_age_days: 30 })
      es.emit('activity', entry)
      // the shared copy is read at once; the form keeps what is typed
      await wait(() => expect(reads(api.calls)).toBe(2))
      await flushPromises()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(true)
      await wrapper.find('[data-testid="settings-discard"]').trigger('click')
      await flushPromises()
      expect(reads(api.calls)).toBe(2)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('30')
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
    })

    it('does not say the Settings changed elsewhere after its own save', async () => {
      const { wrapper, es, change } = await open()
      await type(wrapper, 'reset_age_days', '9')
      change({ reset_age_days: 9 })
      await save(wrapper).trigger('click')
      await flushPromises()
      es.emit('activity', entry)
      await new Promise(r => setTimeout(r, 500))
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('its own save\'s entry coming before the answer is left to the save\'s own read', async () => {
      let release!: () => void
      let current = settingsBody()
      const { wrapper, api, es } = await openPage('/settings', {
        'GET /settings': () => ok(current),
        'PATCH /settings': () => new Promise(resolve => { release = () => resolve(ok(changedBody)) }),
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      current = settingsBody({ reset_age_days: 9 })
      es.emit('activity', entry)
      await wait(() => expect(reads(api.calls)).toBe(2))      // the shared copy, read at once
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
      release()
      await wait(() => expect(reads(api.calls)).toBe(3))
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('its own save stays running through the read after it: no second save', async () => {
      let hold = false
      let release!: () => void
      let current = settingsBody()
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': () => (hold ? new Promise(resolve => { release = () => resolve(ok(current)) }) : ok(current)),
        'PATCH /settings': () => { hold = true; current = settingsBody({ reset_age_days: 9 }); return ok(changedBody) },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(reads(api.calls)).toBe(2)
      expect(save(wrapper).attributes('disabled')).toBeDefined()
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(1)
      release()
      await flushPromises()
      expect(save(wrapper).exists()).toBe(false)
    })

    it('its own save that failed after agentbox stored it reads what is stored, keeping what is typed', async () => {
      let current = settingsBody()
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': () => ok(current),
        'PATCH /settings': () => {
          current = settingsBody({ reset_age_days: 9 })
          return { status: 502, body: { error: { code: 'action_failed', message: 'saved, but not applied' } } }
        },
      })
      await type(wrapper, 'reset_age_days', '9')
      await type(wrapper, 'builds_kept', '5')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(reads(api.calls)).toBe(2)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
      expect((input(wrapper, 'builds_kept').element as HTMLInputElement).value).toBe('5')
      // stored now: no change any more; the other one stays to save
      expect(save(wrapper).text()).toBe('Save 1 change')
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
    })

    it('its own save\'s entry coming after the read reads them once more', async () => {
      const { wrapper, api, es, change } = await open()
      await type(wrapper, 'reset_age_days', '9')
      change({ reset_age_days: 9 })
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(reads(api.calls)).toBe(2)
      es.emit('activity', entry)
      await wait(() => expect(reads(api.calls)).toBe(3))
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
    })

    it('a change from elsewhere during a refused save is said once the save is over', async () => {
      let release!: () => void
      let current = settingsBody()
      const { wrapper, es } = await openPage('/settings', {
        'GET /settings': () => ok(current),
        'PATCH /settings': () => new Promise(resolve => {
          release = () => resolve({ status: 409, body: { error: { code: 'setting_cli_only', message: 'x' } } })
        }),
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      current = settingsBody({ builds_kept: 5 })
      es.emit('activity', entry)
      await new Promise(r => setTimeout(r, 500))
      release()
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(true)
    })

    it('after its own save, a later change from elsewhere is still said', async () => {
      let release!: () => void
      let current = settingsBody()
      const { wrapper, es } = await openPage('/settings', {
        'GET /settings': () => ok(current),
        'PATCH /settings': () => new Promise(resolve => { release = () => resolve(ok(changedBody)) }),
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      current = settingsBody({ reset_age_days: 9 })
      es.emit('activity', entry)               // its own, during the save
      await new Promise(r => setTimeout(r, 500))
      release()
      await flushPromises()
      await type(wrapper, 'builds_kept', '5')
      current = settingsBody({ reset_age_days: 9, rebuild_day: 'fri' })
      es.emit('activity', entry)               // another's, while a field is edited
      await wait(() => expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(true))
    })


    it('"Retry" after a failed read keeps what is typed', async () => {
      let failing = false
      let current = settingsBody()
      const { wrapper } = await openPage('/settings', {
        'GET /settings': () => (failing ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } } : ok(current)),
        'PATCH /settings': () => {
          failing = true
          return { status: 502, body: { error: { code: 'action_failed', message: 'agentbox failed' } } }
        },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(true)
      failing = false
      await wrapper.find('[data-testid="settings-load-error"] button').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(false)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('a saved change whose read failed is taken by the next read as its own, not as one from elsewhere', async () => {
      let failing = false
      let current = settingsBody()
      const { wrapper } = await openPage('/settings', {
        'GET /settings': () => (failing ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } } : ok(current)),
        'PATCH /settings': () => {
          failing = true
          current = settingsBody({ reset_age_days: 9 })
          return ok(changedBody)
        },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(true)
      failing = false
      await wrapper.find('[data-testid="settings-load-error"] button').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
      expect(save(wrapper).exists()).toBe(false)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('a 5xx save that stored, whose read failed too, keeps the other typed fields as the only changes', async () => {
      let failing = false
      let current = settingsBody()
      const { wrapper } = await openPage('/settings', {
        'GET /settings': () => (failing ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } } : ok(current)),
        'PATCH /settings': () => {
          failing = true
          current = settingsBody({ reset_age_days: 9 })
          return { status: 502, body: { error: { code: 'action_failed', message: 'saved, but not applied' } } }
        },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      await type(wrapper, 'builds_kept', '5')
      failing = false
      await wrapper.find('[data-testid="settings-load-error"] button').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
      expect(save(wrapper).text()).toContain('1')
      expect((input(wrapper, 'builds_kept').element as HTMLInputElement).value).toBe('5')
    })

    it('a saved change whose read failed is taken by the next read even when the copy did not change', async () => {
      let failing = false
      let release!: () => void
      let current = settingsBody()
      const { wrapper, es } = await openPage('/settings', {
        'GET /settings': () => (failing ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } } : ok(current)),
        'PATCH /settings': () => new Promise(resolve => { release = () => { failing = true; resolve(ok(changedBody)) } }),
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      current = settingsBody({ reset_age_days: 9 })
      es.emit('activity', entry)              // its own entry, read while the save runs
      await vi.waitFor(() => expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false))
      await new Promise(r => setTimeout(r, 50))
      release()
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-load-error"]').exists()).toBe(true)
      failing = false
      await wrapper.find('[data-testid="settings-load-error"] button').trigger('click')
      await flushPromises()
      expect(save(wrapper).exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(false)
    })

    it('after a failed save whose read failed, a later change from elsewhere still says so', async () => {
      let failing = false
      let current = settingsBody()
      const { wrapper, es } = await openPage('/settings', {
        'GET /settings': () => (failing ? { status: 502, body: { error: { code: 'action_failed', message: 'x' } } } : ok(current)),
        'PATCH /settings': () => {
          failing = true
          return { status: 502, body: { error: { code: 'action_failed', message: 'agentbox failed' } } }
        },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      failing = false
      await wrapper.find('[data-testid="settings-load-error"] button').trigger('click')
      await flushPromises()
      current = settingsBody({ builds_kept: 5 })
      es.emit('activity', entry)
      await vi.waitFor(() => expect(wrapper.find('[data-testid="settings-changed-elsewhere"]').exists()).toBe(true))
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('a failed change of the Settings may have saved (applied or not): it is followed like any other', async () => {
      const { wrapper, api, es, change } = await open()
      change({ reset_age_days: 30 })
      es.emit('activity', { ...entry, outcome: 'failed' })
      await wait(() => expect(reads(api.calls)).toBe(2))
      await flushPromises()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('30')
    })

    it('loads after a reconnect without resume, not after one that resumed', async () => {
      const { api, es } = await open()
      es.emit('hello', { stream: 'x', resumed: true })
      await new Promise(r => setTimeout(r, 500))
      expect(reads(api.calls)).toBe(1)
      es.emit('hello', { stream: 'y', resumed: false })
      await wait(() => expect(reads(api.calls)).toBe(2))
    })
  })

  describe('problems from the backend', () => {
    it('words a refusal at its field in the language shown, also after switching', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 400, body: { error: { code: 'invalid_setting', message: 'Invalid setting', field: 'maintenance_time' } } },
      })
      await type(wrapper, 'maintenance_time', '05:30')
      await save(wrapper).trigger('click')
      await flushPromises()
      const err = () => field(wrapper, 'maintenance_time').find('[data-testid="setting-error"]').text()
      expect(err()).toContain('A setting has a value that is not allowed.')
      await useNuxtApp().$i18n.setLocale('de')
      await flushPromises()
      expect(err()).toContain('Eine Einstellung hat einen unzulässigen Wert.')
      await useNuxtApp().$i18n.setLocale('en')
    })

    it('shows invalid_setting with a field next to that field, translated, and marks nothing as saved', async () => {
      const { wrapper, api } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 400, body: { error: { code: 'invalid_setting', message: 'Invalid setting', field: 'maintenance_time', detail: 'maintenance_time: ungueltiger Wert 04:61 (erlaubt: Uhrzeit HH:MM)' } } },
      })
      const loaded = reads(api.calls)
      await type(wrapper, 'maintenance_time', '05:30')
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(patches(api.calls)).toHaveLength(1)
      const err = field(wrapper, 'maintenance_time').find('[data-testid="setting-error"]')
      expect(err.text()).toContain('A setting has a value that is not allowed.')
      expect(err.text()).toContain('A time as HH:MM')
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(1)
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-saved"]').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('ungueltiger Wert')
      // the edits stay, nothing was reloaded
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
      expect(reads(api.calls)).toBe(loaded)
      expect(save(wrapper).exists()).toBe(true)
    })

    it('shows invalid_setting without a field as a general error', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 400, body: { error: { code: 'invalid_setting', message: 'Invalid setting' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').text()).toContain('A setting has a value that is not allowed.')
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(0)
      expect(wrapper.find('[data-testid="settings-saved"]').exists()).toBe(false)
    })

    it('shows a general failure with Details of its code and message, never as a toast', async () => {
      useState('toasts').value = []
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 502, body: { error: { code: 'action_failed', message: 'agentbox failed', detail: 'secret detail' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"] [data-testid="fault-message"]').text()).toBe('action_failed: agentbox failed')
      expect(wrapper.text()).not.toContain('secret detail')
      expect(useState<unknown[]>('toasts').value).toEqual([])
    })

    it.each([
      [502, 'agentbox_failed'],
      [400, 'unknown_setting'],
      [503, 'network'],
    ])('shows %s %s as a general error', async (status, code) => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status, body: { error: { code, message: 'x' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="settings-saved"]').exists()).toBe(false)
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(0)
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('9')
    })

    it('shows an error for a field this form does not have as a general error', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 400, body: { error: { code: 'invalid_setting', message: 'x', field: 'something_else' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(true)
    })

    it('clears an earlier error when saved again successfully', async () => {
      let fail = true
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': () => fail
          ? { status: 502, body: { error: { code: 'agentbox_failed', message: 'x' } } }
          : ok({ changed: { reset_age_days: { from: 7, to: 9 } }, applies_later: {}, regenerated: null }),
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(true)
      fail = false
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-saved"]').exists()).toBe(true)
    })
  })

  it('shows no tabs before the Settings are read, then the tab of the address', async () => {
    let answer!: (a: ReturnType<typeof ok>) => void
    const { wrapper } = await openPage('/settings?tab=access', { 'GET /settings': () => new Promise<ReturnType<typeof ok>>((resolve) => { answer = resolve }) })
    expect(wrapper.find('[data-testid="settings-loading"]').exists()).toBe(true)
    // not the one tab that needs no Settings, as if the address had named it
    expect(wrapper.find('[data-testid="page-tabs"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notification-prefs"]').exists()).toBe(false)
    answer(ok(settingsBody()))
    await flushPromises()
    expect(wrapper.find('[data-testid="tab-access"]').attributes('data-active')).toBe('true')
    expect(field(wrapper, 'hold_seconds').exists()).toBe(true)
  })

  describe('use default and discard', () => {
    it('"Use default" puts the default into the field', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody({ reset_age_days: 14, rebuild_day: 'fri', young_domain_days: 28 })),
      })
      await field(wrapper, 'reset_age_days').find('[data-testid="setting-restore"]').trigger('click')
      await flushPromises()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('7')
      expect(field(wrapper, 'reset_age_days').find('[data-testid="setting-restore"]').exists()).toBe(false)
      await field(wrapper, 'rebuild_day').find('[data-testid="setting-restore"]').trigger('click')
      await show(wrapper, 'young_domain_days')
      await field(wrapper, 'young_domain_days').find('[data-testid="setting-restore"]').trigger('click')
      await flushPromises()
      expect((input(wrapper, 'young_domain_days').element as HTMLSelectElement).value).toBe('14')
      await show(wrapper, 'rebuild_day')
      expect((input(wrapper, 'rebuild_day').element as HTMLSelectElement).value).toBe('sun')
      expect(save(wrapper).text()).toBe('Save 3 changes')
    })

    it('"Discard changes" restores the loaded values and sends nothing', async () => {
      const { wrapper, api } = await openPage('/settings', { 'GET /settings': ok(settingsBody({ reset_age_days: 14 })) })
      await type(wrapper, 'reset_age_days', '0')
      await type(wrapper, 'maintenance_time', '06:00')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-problems"]').exists()).toBe(true)
      await wrapper.find('[data-testid="settings-discard"]').trigger('click')
      await flushPromises()
      expect((input(wrapper, 'reset_age_days').element as HTMLInputElement).value).toBe('14')
      expect((input(wrapper, 'maintenance_time').element as HTMLInputElement).value).toBe('02:00')
      expect(save(wrapper).exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-discard"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="settings-problems"]').exists()).toBe(false)
      expect(wrapper.findAll('[data-testid="setting-error"]')).toHaveLength(0)
      expect(patches(api.calls)).toHaveLength(0)
    })

    it('"Discard changes" also removes a general save error', async () => {
      const { wrapper } = await openPage('/settings', {
        'GET /settings': ok(settingsBody()),
        'PATCH /settings': { status: 502, body: { error: { code: 'agentbox_failed', message: 'x' } } },
      })
      await type(wrapper, 'reset_age_days', '9')
      await save(wrapper).trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(true)
      await wrapper.find('[data-testid="settings-discard"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('[data-testid="settings-save-error"]').exists()).toBe(false)
    })
  })

  it('shows a key it does not know with the API text, at the end', async () => {
    const body = settingsBody()
    ;(body.settings as Record<string, unknown>).future_key = { value: 5, default: 5, is_default: true, applies_later: 'beim naechsten Mal', allowed: 'ganze Zahl' }
    const { wrapper, api } = await openPage('/settings', {
      'GET /settings': ok(body),
      'PATCH /settings': ok(changedBody),
    })
    // after the known groups, a tab of its own
    expect(wrapper.findAll('[role="tab"]').map(t => t.attributes('data-testid'))).toEqual(['tab-schedule', 'tab-newVms', 'tab-access', 'tab-controlRoom', 'tab-other', 'tab-notifications'])
    await openTab(wrapper, 'other')
    const rows = wrapper.findAll('[data-testid="setting"]')
    expect(rows).toHaveLength(1)
    expect(rows.at(-1)!.attributes('data-key')).toBe('future_key')
    expect(rows.at(-1)!.text()).toContain('future_key')
    expect(rows.at(-1)!.find('[data-testid="setting-later"]').text()).toBe('beim naechsten Mal')
    await type(wrapper, 'future_key', '6')
    await save(wrapper).trigger('click')
    await flushPromises()
    expect(patches(api.calls)[0]!.body).toEqual({ future_key: '6' })
  })

  it('renders in German', async () => {
    const { wrapper, api } = await openPage('/settings', {
      'GET /settings': ok(settingsBody({ reset_age_days: 14, rebuild_day: 'fri' })),
      'PATCH /settings': { status: 400, body: { error: { code: 'invalid_setting', message: 'x', field: 'maintenance_time' } } },
    })
    await useNuxtApp().$i18n.setLocale('de')
    await flushPromises()
    const age = field(wrapper, 'reset_age_days')
    expect(age.text()).toContain('Alter für den Reset')
    expect(age.find('[data-testid="setting-default"]').text()).toBe('Standard: 7')
    expect(age.find('[data-testid="setting-restore"]').text()).toBe('Standard verwenden')
    expect(field(wrapper, 'rebuild_day').find('[data-testid="setting-default"]').text()).toBe('Standard: Sonntag')
    expect(field(wrapper, 'maintenance_time').text()).toContain('Wartungsfenster')
    expect(field(wrapper, 'builds_kept').find('[data-testid="setting-later"]').text()).toMatch(/^Gilt ab dem nächsten Build/)
    expect(wrapper.find('[data-testid="settings-host-only"]').text()).toContain('Das Passwort des Control Room')
    expect(wrapper.findAll('[role="tab"]').map(t => t.text())).toEqual(['Resets und Builds', 'Neue VMs', 'Allowlist und Erkennung', 'Control Room', 'Benachrichtigungen'])
    await show(wrapper, 'default_language')
    expect(field(wrapper, 'default_language').find('[data-testid="setting-default"]').text()).toBe('Standard: Sprache des Browsers')
    expect(field(wrapper, 'default_language').find('option[value="browser"]').text()).toBe('Sprache des Browsers')
    // no backend text in English or without its umlauts, in any tab
    for (const group of SETTING_GROUPS) {
      await openTab(wrapper, group.id)
      expect(wrapper.find('[data-testid="settings-form"]').text(), group.id).not.toContain('naechsten')
    }
    await openTab(wrapper, 'schedule')

    await type(wrapper, 'reset_age_days', '0')
    expect(save(wrapper).text()).toBe('1 Änderung speichern')
    await type(wrapper, 'rebuild_day', 'mon')
    expect(save(wrapper).text()).toBe('2 Änderungen speichern')
    await save(wrapper).trigger('click')
    await flushPromises()
    expect(field(wrapper, 'reset_age_days').find('[data-testid="setting-error"]').text()).toBe('Eine ganze Zahl von 1 bis 365.')
    await type(wrapper, 'reset_age_days', '15')
    await type(wrapper, 'maintenance_time', '05:00')
    await save(wrapper).trigger('click')
    await flushPromises()
    expect(patches(api.calls)).toHaveLength(1)
    expect(field(wrapper, 'maintenance_time').find('[data-testid="setting-error"]').text()).toContain('Eine Einstellung hat einen unzulässigen Wert.')
    expect(wrapper.text()).not.toContain('A setting has a value')
  })

  it('shows the German saved note with plural forms', async () => {
    const { wrapper } = await openPage('/settings', {
      'GET /settings': ok(settingsBody()),
      'PATCH /settings': ok({ changed: { reset_age_days: { from: 7, to: 9 }, builds_kept: { from: 3, to: 4 } }, applies_later: { builds_kept: 'ab dem naechsten Build' }, regenerated: null }),
    })
    await useNuxtApp().$i18n.setLocale('de')
    await type(wrapper, 'reset_age_days', '9')
    await save(wrapper).trigger('click')
    await flushPromises()
    const note = wrapper.find('[data-testid="settings-saved"]').text()
    expect(note).toContain('2 Einstellungen gespeichert.')
    expect(note).toContain('gilt später')
  })
})

describe('Notifications preferences', () => {
  useFreshApp()

  const prefs = (w: Page) => w.find('[data-testid="notification-prefs"]')
  const switches = (w: Page) => w.findAll('[data-testid="notify-kind"]')
  const kinds = ['alert', 'held', 'github-refused', 'build-failed', 'build-rejected', 'host-reboot', 'temperature']
  const toggle = (w: Page, kind: string) => w.find(`[data-testid="notify-kind"][data-kind="${kind}"] [role="switch"]`)
  const checked = (w: Page, kind: string) => toggle(w, kind).attributes('aria-checked')

  function stubNotification(permission: NotificationPermission | undefined, answer: NotificationPermission = 'granted') {
    if (permission === undefined) {
      vi.stubGlobal('Notification', undefined)
      return null
    }
    const request = vi.fn(async () => answer)
    vi.stubGlobal('Notification', Object.assign(function Notification() {}, { permission, requestPermission: request }))
    return request
  }

  const open = () => {
    resetNotificationsForTests()
    return openPage('/settings?tab=notifications', { 'GET /settings': ok(settingsBody()) })
  }

  it('asks for permission with a button when the permission is still open', async () => {
    const request = stubNotification('default', 'granted')
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="notify-granted"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-ask"]').text()).toContain('Allow notifications')
    expect(request).not.toHaveBeenCalled()
    await wrapper.find('[data-testid="notify-ask"] button').trigger('click')
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-granted"]').text()).toContain('This browser may show notifications.')
  })

  it('shows the blocked state when the user refuses', async () => {
    const request = stubNotification('default', 'denied')
    const { wrapper } = await open()
    await wrapper.find('[data-testid="notify-ask"] button').trigger('click')
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="notify-denied"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(false)
  })

  it('shows that notifications are allowed', async () => {
    stubNotification('granted')
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="notify-granted"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-denied"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-unsupported"]').exists()).toBe(false)
  })

  it('shows that notifications are blocked, without a button', async () => {
    stubNotification('denied')
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="notify-denied"]').text()).toContain('Notifications are blocked for this site.')
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(false)
    expect(prefs(wrapper).text()).not.toContain('Allow notifications')
  })

  it('says so when the browser has no notifications', async () => {
    stubNotification(undefined)
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="notify-unsupported"]').text()).toContain('cannot show notifications')
    expect(wrapper.find('[data-testid="notify-ask"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-granted"]').exists()).toBe(false)
  })

  it('follows a permission changed in the browser while the page is open', async () => {
    stubNotification('denied')
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="notify-denied"]').exists()).toBe(true)
    ;(Notification as unknown as { permission: string }).permission = 'granted'
    window.dispatchEvent(new Event('focus'))
    await flushPromises()
    expect(wrapper.find('[data-testid="notify-denied"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notify-granted"]').exists()).toBe(true)
  })

  it('shows a switch per kind, all on at first', async () => {
    stubNotification('granted')
    const { wrapper } = await open()
    expect(switches(wrapper).map(s => s.attributes('data-kind'))).toEqual(kinds)
    for (const kind of kinds) expect(checked(wrapper, kind), kind).toBe('true')
    expect(prefs(wrapper).text()).toContain('Failed Builds')
  })

  it('stores each switch in this browser and restores it on the next visit', async () => {
    stubNotification('granted')
    const first = await open()
    await toggle(first.wrapper, 'build-failed').trigger('click')
    await toggle(first.wrapper, 'temperature').trigger('click')
    await flushPromises()
    expect(checked(first.wrapper, 'build-failed')).toBe('false')
    expect(checked(first.wrapper, 'temperature')).toBe('false')
    expect(checked(first.wrapper, 'alert')).toBe('true')
    expect(JSON.parse(localStorage.getItem('agentbox-notifications')!)).toEqual({
      alert: true, held: true, 'github-refused': true, 'build-failed': false, 'build-rejected': true, 'host-reboot': true, temperature: false,
    })
    first.wrapper.unmount()

    // a later mount reads it again
    const second = await open()
    expect(checked(second.wrapper, 'build-failed')).toBe('false')
    expect(checked(second.wrapper, 'temperature')).toBe('false')
    expect(checked(second.wrapper, 'alert')).toBe('true')
    // and a switch can be turned on again
    await toggle(second.wrapper, 'build-failed').trigger('click')
    await flushPromises()
    expect(JSON.parse(localStorage.getItem('agentbox-notifications')!)['build-failed']).toBe(true)
  })

  it('keeps the switches when the browser has no notifications, and ignores unreadable storage', async () => {
    stubNotification(undefined)
    localStorage.setItem('agentbox-notifications', '{nonsense')
    const { wrapper } = await open()
    for (const kind of kinds) expect(checked(wrapper, kind), kind).toBe('true')
    await toggle(wrapper, 'alert').trigger('click')
    await flushPromises()
    expect(checked(wrapper, 'alert')).toBe('false')
  })

  it('shows the section in German', async () => {
    stubNotification('default')
    const { wrapper } = await open()
    await useNuxtApp().$i18n.setLocale('de')
    await flushPromises()
    expect(wrapper.find('[data-testid="tab-notifications"]').text()).toBe('Benachrichtigungen')
    expect(prefs(wrapper).text()).toContain('Die Auswahl gilt nur für diesen Browser')
    expect(prefs(wrapper).text()).toContain('Benachrichtigungen erlauben')
  })
})
