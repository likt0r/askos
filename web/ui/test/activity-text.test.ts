// Activity entries in the UI language (#69): the sentence of an entry's code (its action) and
// parameters, in English and German; a failure with its translated error code; agentbox's stored
// text for an action this UI does not know, for entries from before (no code), for an error code
// it does not know and for a sentence missing a parameter.
import { mountSuspended } from '@nuxt/test-utils/runtime'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { defineComponent, h } from 'vue'
import { UApp } from '#components'
import ActivityList from '~/components/activity/ActivityList.vue'
import { activityText, SENTENCES } from '~/utils/activity'
import { formatClock } from '~/utils/clock'
import { formatHostBytes } from '~/utils/host'
import en from '../i18n/locales/en'
import de from '../i18n/locales/de'
import type { ActivityEntry, Translator } from '~/utils/activity'

const at = (n: number) => `2026-11-09T12:${String(59 - n).padStart(2, '0')}:00.000000Z`

function coded(n: number, action: string, params: Record<string, string>, description: string,
  over: Partial<ActivityEntry> = {}): ActivityEntry {
  return { time: at(n), vm: 'work', actor: 'timer', kind: 'action', action, outcome: 'ok', description, code: action, params, ...over }
}

const ENTRIES: ActivityEntry[] = [
  coded(0, 'allow', { domain: 'pypi.org', scope: 'all', duration: '1h' }, 'Allow pypi.org for all VMs for 1 hour'),
  coded(1, 'allow', { domain: 'evil.example', scope: 'work', temporary: 'true' },
    'Allow evil.example temporarily: evil.example is suspicious (exfil). Allowing it only with --force',
    { outcome: 'failed', error: 'domain_suspicious', error_params: { domain: 'evil.example' } }),
  coded(2, 'extend', { domain: 'a.example', scope: 'all', duration: '8h', force: 'true' },
    'Extend the Allowlist entry a.example for all VMs by 8 hours with --force'),
  coded(3, 'reset.postponed', { reason: 'gui-connected', image: 'base', build: '20261101' },
    'Automatic Reset onto Build base-20261101 postponed (a device is connected)'),
  coded(4, 'build.ok', { image: 'base', build: '20261109-120000', release: '0.3.0', removed: '2', reason: 'update' },
    'Update: Build base-20261109-120000 done (Release 0.3.0), 2 old Builds removed', { vm: null }),
  coded(5, 'signin.failed', {}, 'Sign-in with a wrong password', { vm: null, outcome: 'failed' }),
  coded(6, 'alert', { domain: 'paste.example', signals: 'paste, young' }, 'Alert: paste.example (paste,young)'),
  coded(7, 'reset', { no_start: 'true' }, 'Reset without start: interrupted',
    { outcome: 'failed', error: 'interrupted', error_params: {} }),
  coded(8, 'reset.update', { image: 'base', skipped: 'true', failed_builds: 'base' },
    'No Reset after the Update: the Build of base failed', { outcome: 'failed' }),
  coded(9, 'wake.not-responding', { reason: 'orca-not-answering' },
    'The VM is not responding: Orca does not answer (the guest agent answers)', { outcome: 'failed' }),
  // a failure without an error code: what failed, as agentbox said it
  coded(10, 'build.failed', { image: 'base', build: '20261109-120000', message: 'podman build failed (exit 1)' },
    'Build base-20261109-120000 failed: podman build failed (exit 1)', { vm: null, outcome: 'failed' }),
  // no Release known: no part for it
  coded(11, 'build.ok', { image: 'base', build: '20261109-120000' }, 'Build base-20261109-120000 done (Release None)',
    { vm: null }),
  // agentbox's stored text, unchanged
  coded(12, 'frobnicate', { thing: 'x' }, 'Frobnicate x'),
  { time: at(13), vm: 'work', actor: 'x', kind: 'allowlist', action: 'allow', outcome: 'ok', description: 'Freigabe example.org' },
  coded(14, 'pause', {}, 'Pause: something new', { outcome: 'failed', error: 'made_up_code' }),
  coded(15, 'allow', {}, 'Allow : No such VM: x', { outcome: 'failed', error: 'vm_not_found' }),
  // the generic code: agentbox's own message says more
  coded(16, 'reset', {}, 'Reset: error: failed to get domain', { outcome: 'failed', error: 'action_failed' }),
  // the Container image cleanup: the change, a run that removed something, a failed run
  coded(17, 'set-container-image-cleanup', { enabled: 'true', days: '14' }, 'Container image cleanup on, after 14 days'),
  coded(18, 'set-container-image-cleanup', { enabled: 'false' }, 'Container image cleanup off'),
  coded(19, 'set-container-image-cleanup', { days: '3' }, 'Container image cleanup after 3 days'),
  coded(20, 'container-image-cleanup.removed', { removed: '2', freed_bytes: '1610612736', days: '7' }, 'Container image cleanup removed 2'),
  coded(21, 'container-image-cleanup.failed', { days: '7' }, 'Container image cleanup failed',
    { outcome: 'failed', error: 'guest_agent_unavailable', error_params: {} }),
  // a sign-in link: made on the Host, used in a browser, refused
  coded(22, 'sign-in-link', {}, 'Create a sign-in link for the Control Room', { vm: null, kind: 'credentials', actor: 'owner' }),
  coded(23, 'signin.link', {}, 'Signed in with a sign-in link', { vm: null, kind: 'signin' }),
  coded(24, 'signin.link-refused', {}, 'Sign-in with a used, expired or unknown sign-in link',
    { vm: null, kind: 'signin', outcome: 'failed' }),
  // an SSH change that is saved but not applied yet: the change, then why it waits
  coded(25, 'ssh.key-removed', { fingerprint: 'SHA256:abc', name: 'laptop' },
    'Remove the SSH key SHA256:abc (laptop): work: the change is saved, but the VM did not take it',
    { outcome: 'failed', error: 'ssh_pending', error_params: { vm: 'work' } }),
  coded(26, 'ssh.disabled', {}, 'Turn SSH access off: work: the change is saved, but not applied',
    { outcome: 'failed', error: 'ssh_not_applied', error_params: { vm: 'work', finish: 'agentbox set-ssh work off' } }),
  // a device that paired with Orca or is gone, as `agentbox watch` found
  coded(27, 'pairing.device-added', { id: 'laptop-1', name: 'ThinkPad', scope: 'mobile' },
    'Device paired with Orca: ThinkPad (laptop-1, mobile)', { kind: 'pairing', actor: 'watch' }),
  coded(28, 'pairing.device-removed', { id: 'tablet-1', scope: 'runtime' },
    'Paired device gone from Orca: no name (tablet-1, runtime)', { kind: 'pairing', actor: 'watch' }),
  // the VM's own hold time (#39), set, refused and removed
  coded(29, 'set-hold-time', { seconds: '10' }, 'Hold time 10 s'),
  coded(30, 'set-hold-time', { seconds: '121' }, 'Hold time 121 s: hold time (seconds) must be a whole number from 0 to 120',
    { outcome: 'failed', error: 'invalid_hold_seconds', error_params: { low: '0', high: '120' } }),
  coded(31, 'unset-hold-time', {}, 'Hold time from the Settings'),
]

const STORED = ['Frobnicate x', 'Freigabe example.org', 'Pause: something new', 'Allow : No such VM: x',
  'Reset: error: failed to get domain']

// an entry by its stored text, and its row: the list shows ENTRIES in their order, newest first
function entry(description: string): ActivityEntry {
  const found = ENTRIES.find(e => e.description === description)
  if (!found) throw new Error(`no entry "${description}"`)
  return found
}
const row = (description: string) => ENTRIES.indexOf(entry(description))

const EN = [
  'Allow pypi.org for all VMs for 1 hour',
  'Allow evil.example temporarily: This destination has strong Signals, which block it whatever the Allowlist says; only lifting the Signal on the Host lets it through.',
  'Extend the Allowlist entry a.example for all VMs by 8 hours with --force',
  'Automatic Reset onto Build base-20261101 postponed (a device is connected)',
  'Update: Build base-20261109-120000 done (Release 0.3.0), old Builds removed: 2',
  'Sign-in with a wrong password',
  'Alert: paste.example (Paste service, Young domain)',
  'Reset without start: Interrupted.',
  'No Reset after the Update of base: the Build of base failed',
  'The VM is not responding: Orca does not answer (the guest agent answers)',
  'Build base-20261109-120000 failed: podman build failed (exit 1)',
  'Build base-20261109-120000 done',
  ...STORED,
  'Container image cleanup on, after 14 days',
  'Container image cleanup off',
  'Container image cleanup after 3 days',
  'Container image cleanup removed 2 Container images and freed 1.5 GiB (unused for more than 7 days)',
  'Container image cleanup failed: The VM\'s guest agent does not answer.',
  'Create a sign-in link for the Control Room',
  'Signed in with a sign-in link',
  'Sign-in with a used, expired or unknown sign-in link',
  'Remove the SSH key SHA256:abc (laptop): The change is saved, but the running VM has not taken it yet. Each '
  + 'connection to its SSH port hands it over first and is refused until the VM takes it.',
  'Turn SSH access off: The change is saved, but a step on the Host that applies it failed. agentbox set-ssh work '
  + 'off on the Host finishes it.',
  'Device ThinkPad paired with Orca (mobile, ID laptop-1)',
  'A Paired device without a name is gone from Orca (runtime, ID tablet-1)',
  'Hold for an entry: 10 s',
  'Hold for an entry: 121 s: The hold time must be a whole number of seconds from 0 to 120.',
  'Hold for an entry from the Settings',
]

const DE = [
  'Freigabe pypi.org für alle VMs für 1 Stunde',
  'Freigabe evil.example vorübergehend: Dieses Ziel hat starke Merkmale, die es sperren, was immer die Allowlist sagt; nur wenn das Merkmal auf dem Host aufgehoben wird, kommt es durch.',
  'Freigabe a.example für alle VMs verlängern um 8 Stunden mit --force',
  'Automatischer Reset auf Build base-20261101 verschoben (ein Gerät ist verbunden)',
  'Update: Build base-20261109-120000 fertig (Release 0.3.0), alte Builds entfernt: 2',
  'Anmeldung mit falschem Passwort',
  'Verdacht: paste.example (Paste-Dienst, Junge Domain)',
  'Reset ohne Start: Abgebrochen.',
  'Kein Reset nach dem Update von base: der Build von base ist gescheitert',
  'VM antwortet nicht: Orca antwortet nicht (der Gast-Agent antwortet)',
  'Build base-20261109-120000 gescheitert: podman build failed (exit 1)',
  'Build base-20261109-120000 fertig',
  ...STORED,
  'Container-Images aufräumen an, nach 14 Tagen',
  'Container-Images aufräumen aus',
  'Container-Images aufräumen nach 3 Tagen',
  'Container-Images aufräumen hat 2 Container-Images entfernt und 1.5 GiB frei gemacht (länger als 7 Tage ungenutzt)',
  'Container-Images aufräumen fehlgeschlagen: Der Gast-Agent der VM antwortet nicht.',
  'Anmeldelink für den Control Room erzeugen',
  'Mit Anmeldelink angemeldet',
  'Anmeldung mit benutztem, abgelaufenem oder unbekanntem Anmeldelink',
  'SSH-Schlüssel SHA256:abc (laptop) entfernen: Die Änderung ist gespeichert, aber die laufende VM hat sie noch nicht '
  + 'übernommen. Jede Verbindung zu ihrem SSH-Port übergibt sie zuerst und wird abgewiesen, bis die VM sie übernimmt.',
  'SSH-Zugang ausschalten: Die Änderung ist gespeichert, aber ein Schritt auf dem Host, der sie anwendet, ist '
  + 'fehlgeschlagen. agentbox set-ssh work off auf dem Host holt das nach.',
  'Gerät ThinkPad mit Orca gekoppelt (mobil, ID laptop-1)',
  'Gekoppeltes Gerät ohne Namen ist nicht mehr in Orca (Runtime, ID tablet-1)',
  'Auf einen Eintrag warten: 10 s',
  'Auf einen Eintrag warten: 121 s: Die Wartezeit muss eine ganze Zahl von Sekunden von 0 bis 120 sein.',
  'Auf einen Eintrag warten aus den Einstellungen',
]

async function list(entries: ActivityEntry[]) {
  // under UApp, as in the app: a failed entry's icon has a tooltip
  const wrapper = await mountSuspended(defineComponent({ setup: () => () => h(UApp, null, { default: () => h(ActivityList, { entries }) }) }))
  const texts = wrapper.findAll('[data-testid="activity-text"]')
  return {
    // without the words for screen readers that say it failed
    shown: texts.map(el => el.text().replace(el.find('.sr-only').text(), '').trim()),
    titles: texts.map(el => el.attributes('title')),
  }
}

describe('Activity in the UI language', () => {
  beforeEach(async () => {
    await useNuxtApp().$i18n.setLocale('en')
  })
  afterEach(async () => {
    await useNuxtApp().$i18n.setLocale('en')
  })

  it('words each entry from its code and parameters, a failure with its error', async () => {
    const { shown, titles } = await list(ENTRIES)
    expect(shown).toEqual(EN)
    // agentbox's text on hover where it says something else
    const refused = ENTRIES.find(e => e.error === 'domain_suspicious')!
    expect(titles[row('Allow pypi.org for all VMs for 1 hour')]).toBeUndefined()
    expect(titles[row(refused.description)]).toBe(refused.description)
    expect(titles[row('Build base-20261109-120000 failed: podman build failed (exit 1)')]).toBeUndefined()
    expect(titles[row('Freigabe example.org')]).toBeUndefined()
  })

  it('in German, and what it cannot word stays as stored', async () => {
    await useNuxtApp().$i18n.setLocale('de')
    const { shown, titles } = await list(ENTRIES)
    expect(shown).toEqual(DE)
    expect(titles[row('Allow pypi.org for all VMs for 1 hour')]).toBe('Allow pypi.org for all VMs for 1 hour')
    expect(STORED.map(d => titles[row(d)])).toEqual(STORED.map(() => undefined))
  })

  it('words the token service\'s entries, a refusal with its reason, an error with its message', async () => {
    const github = (n: number, action: string, params: Record<string, string>, description: string, outcome = 'failed') =>
      coded(n, action, params, description, { kind: 'github', actor: 'VM work', outcome })
    const entries = [
      github(0, 'github.token', { repository: 'likt0r/askos', expires: '2026-11-09T13:00:00Z', app_id: '12345' },
        'GitHub token for likt0r/askos until 2026-11-09T13:00:00Z by App 12345', 'ok'),
      github(1, 'github.refused', { request: 'evil/repo', repository: 'evil/repo', reason: 'owner-not-allowed' },
        'GitHub token for evil/repo refused: evil is not a GitHub owner of the VM work'),
      github(2, 'github.error', { request: 'a/b', repository: 'a/b', message: 'TimeoutError(\'timed out\')' },
        'GitHub token for a/b failed: TimeoutError(\'timed out\')'),
      github(3, 'github.refused', { request: 'a/b', repository: 'a/b', reason: 'github-status', status: '502' },
        'GitHub token for a/b refused: GitHub answered 502'),
      // a reason this UI does not know, and one without the parameter it needs
      github(4, 'github.refused', { request: 'a/b', reason: 'made-up' }, 'GitHub token for a/b refused: something new'),
      github(5, 'github.refused', { request: 'a/b', reason: 'github-status' }, 'GitHub token for a/b refused: GitHub answered 500'),
    ]
    // until when, in the UI's language and the browser's time zone, and by which App
    expect((await list(entries)).shown).toEqual([
      `GitHub token for likt0r/askos until ${formatClock('2026-11-09T13:00:00Z', 'en')} (App ID 12345)`,
      'GitHub token for evil/repo refused: its owner is not a GitHub owner of the VM',
      'GitHub token for a/b failed: TimeoutError(\'timed out\')',
      'GitHub token for a/b refused: GitHub answered with the error 502',
      'GitHub token for a/b refused: something new',
      'GitHub token for a/b refused: GitHub answered 500',
    ])
    await useNuxtApp().$i18n.setLocale('de')
    expect((await list(entries)).shown).toEqual([
      `GitHub-Token für likt0r/askos bis ${formatClock('2026-11-09T13:00:00Z', 'de')} (App-ID 12345)`,
      'GitHub-Token für evil/repo abgelehnt: ihr Owner ist kein GitHub-Owner der VM',
      'GitHub-Token für a/b gescheitert: TimeoutError(\'timed out\')',
      'GitHub-Token für a/b abgelehnt: GitHub antwortete mit dem Fehler 502',
      'GitHub token for a/b refused: something new',
      'GitHub token for a/b refused: GitHub answered 500',
    ])
  })

  it('words the Anthropic route\'s requests and refusals, never more than the route logged', async () => {
    const claude = (n: number, action: string, params: Record<string, string>, description: string, outcome = 'failed') =>
      coded(n, action, params, description, { kind: 'claude', actor: 'VM work', outcome })
    const entries = [
      claude(0, 'claude.request', { method: 'POST', path: '/v1/messages', status: '200', model: 'claude-opus-5-5',
        seconds: '12.34', bytes: '45678', request_id: 'req_011' }, 'Claude POST /v1/messages 200, ...', 'ok'),
      claude(1, 'claude.request', { method: 'POST', path: '/v1/messages', status: '200', model: '-', seconds: '0.50',
        bytes: '512', request_id: '-', interrupted: 'yes' }, 'Claude POST /v1/messages 200, ..., interrupted'),
      claude(2, 'claude.refused', { reason: 'no-token', message: 'no Claude token is stored for the VM work' },
        'Claude request refused: no Claude token is stored for the VM work'),
      // a reason this UI does not know
      claude(3, 'claude.refused', { reason: 'made-up', message: 'x' }, 'Claude request refused: something new'),
    ]
    expect((await list(entries)).shown).toEqual([
      'Claude POST /v1/messages: 200, claude-opus-5-5, 12.34 s, 44.6 KiB',
      'Claude POST /v1/messages: 200, -, 0.50 s, 512 B, interrupted',
      'Claude request refused: no Claude token is stored for the VM',
      'Claude request refused: something new',
    ])
    await useNuxtApp().$i18n.setLocale('de')
    expect((await list(entries)).shown).toEqual([
      'Claude POST /v1/messages: 200, claude-opus-5-5, 12.34 s, 44.6 KiB',
      'Claude POST /v1/messages: 200, -, 0.50 s, 512 B, abgebrochen',
      'Claude-Anfrage abgelehnt: für die VM ist kein Claude-Token gespeichert',
      'Claude request refused: something new',
    ])
  })

  it('has the words of every sentence in both languages', async () => {
    const params: Record<string, string> = {
      domain: 'd.example', scope: 'all', duration: '1h', target: 'priv', image: 'base', build: '20261101', mib: '8192',
      minutes: '30', category: 'paste', owners: 'a',
      app_id: '1', settings: 'maintenance_time', reason: 'idle', signals: 'young', images: 'base', release: '0.3.0',
      repository: 'a/b', request: 'a/b', folder: '/home/a/foo', files: '3', bytes: '120', env: 'A=1', names: 'A',
      enabled: 'true', days: '7', removed: '2', freed_bytes: '2048', time: '02:00',
      name: 'dms', sha256: 'a1b2c3', version: '20261116-120000', created: 'true', id: 'dev-1',
      method: 'POST', path: '/v1/messages', status: '200', model: 'claude-x', seconds: '1.20',
    }
    // a reason the sentence knows, where it is a code of its own
    const reasons: Record<string, string> = { 'wake.not-responding': 'system-not-booted', 'github.refused': 'not-installed',
      'maintenance.skipped': 'already-ran', 'claude.refused': 'wrong-placeholder' }
    const entries = Object.keys(SENTENCES).map((action, n) => coded(n % 60, action,
      reasons[action] ? { ...params, reason: reasons[action] } : params, 'STORED'))
    for (const language of ['en', 'de']) {
      await useNuxtApp().$i18n.setLocale(language)
      const { shown } = await list(entries)
      shown.forEach((text, i) => {
        expect(text, `${language} ${entries[i]!.action}`).not.toBe('STORED')
        expect(text, `${language} ${entries[i]!.action}`).not.toMatch(/activity\.|\{|\}/)
      })
    }
  })
})

describe('Activity text (unit)', () => {
  // a stand-in for vue-i18n: every key known except errors.made_up_code, values shown
  const tr: Translator = {
    t: (key, values) => (values && Object.keys(values).length ? `${key} ${JSON.stringify(values)}` : key),
    te: key => key !== 'errors.made_up_code',
  }

  it('keeps the stored text without a code, or for an action it does not know', () => {
    expect(entry('Freigabe example.org').code).toBeUndefined()
    expect(activityText(entry('Freigabe example.org'), tr)).toBe('Freigabe example.org')
    expect(SENTENCES).not.toHaveProperty('frobnicate')
    expect(activityText(entry('Frobnicate x'), tr)).toBe('Frobnicate x')
    expect(activityText({ ...ENTRIES[0]!, code: undefined }, tr)).toBe(ENTRIES[0]!.description)
  })

  it('names a token\'s end, its App and a cleanup\'s days only where the entry has them', () => {
    const say = (key: string, values: Record<string, string>) => `activity.actions.${key} ${JSON.stringify(values)}`
    const part = (key: string, values: Record<string, string>) => `activity.parts.${key} ${JSON.stringify(values)}`
    const token = (params: Record<string, string>) => activityText(coded(0, 'github.token', params, 'stored'), tr)
    const until = formatClock('2026-11-09T13:00:00Z', 'en')
    expect(token({ repository: 'a/b' })).toBe(say('githubToken', { repository: 'a/b' }))
    expect(token({ repository: 'a/b', expires: '2026-11-09T13:00:00Z' })).toBe(say('githubTokenUntil', { repository: 'a/b', until }))
    expect(token({ repository: 'a/b', app_id: '7' })).toBe(`${say('githubToken', { repository: 'a/b' })} ${part('githubApp', { app: '7' })}`)
    const cleanup = (params: Record<string, string>) => activityText(coded(0, 'container-image-cleanup.removed', params, 'stored'), tr)
    expect(cleanup({ removed: '1', freed_bytes: '1024' })).toBe(say('cleanupRemovedOne', { removed: '1', freed: formatHostBytes(1024) }))
    expect(cleanup({ removed: '1', freed_bytes: '1024', days: '7' }))
      .toBe(`${say('cleanupRemovedOne', { removed: '1', freed: formatHostBytes(1024) })} ${part('unusedFor', { days: '7' })}`)
  })

  it('words a refused restore of a Recipe from its name and version, with its error', () => {
    const refused = coded(0, 'recipe.restore', { name: 'dms', version: '20261202-122203' }, 'stored',
      { outcome: 'failed', error: 'image_exists', error_params: { image: 'dms' } })
    expect(activityText(refused, tr)).toBe(`activity.actions.recipeRestore ${JSON.stringify({ name: 'dms', version: '20261202-122203' })}: `
      + `errors.image_exists ${JSON.stringify({ field: '', image: 'dms' })}`)
  })

  it('names a Regex entry by its pattern (ADR 0013)', () => {
    const pattern = (p: string) => `activity.parts.pattern ${JSON.stringify({ pattern: p })}`
    expect(activityText(coded(0, 'watch-add', { regex: '^drop$', category: 'paste' }, 'stored'), tr))
      .toBe(`activity.actions.watchAddCategory ${JSON.stringify({ domain: pattern('^drop$'), category: 'paste' })}`)
    expect(activityText(coded(0, 'disallow', { regex: '^m$', scope: 'work' }, 'stored'), tr))
      .toBe(`activity.actions.disallow ${JSON.stringify({ entry: pattern('^m$') })}`)
    expect(activityText(coded(0, 'mark-harmless', { regex: '^m$' }, 'stored'), tr))
      .toBe(`activity.actions.markHarmless ${JSON.stringify({ domain: pattern('^m$') })}`)
  })

  it('words a Forbid and how it meets the Allowlist (ADR 0024)', () => {
    const say = (key: string, values: Record<string, string>) => `activity.actions.${key} ${JSON.stringify(values)}`
    const part = (key: string, values: Record<string, string>) => `activity.parts.${key} ${JSON.stringify(values)}`
    expect(activityText(coded(0, 'forbid', { domain: 'ads.example', scope: 'work', duration: '8h' }, 'stored'), tr))
      .toBe(`${say('forbid', { entry: 'ads.example' })} ${part('for', { duration: 'allowlist.durations.8h' })}`)
    expect(activityText(coded(0, 'forbid', { domain: 'ads.example', scope: 'work', allowlist_unreadable: 'true' }, 'stored'), tr))
      .toBe(`${say('forbid', { entry: 'ads.example' })} activity.parts.allowlistUnreadable`)
    expect(activityText(coded(0, 'unforbid', { domain: 'ads.example', scope: 'work' }, 'stored'), tr))
      .toBe(say('unforbid', { entry: 'ads.example' }))
    expect(activityText(coded(0, 'forbid-extend', { domain: 'ads.example', scope: 'work', duration: '1h' }, 'stored'), tr))
      .toBe(`${say('forbidExtend', { entry: 'ads.example' })} ${part('by', { duration: 'allowlist.durations.1h' })}`)
    expect(activityText(coded(0, 'allowlist.forbid-expired', { domain: 'ads.example', scope: 'work' }, 'stored'), tr))
      .toBe(say('forbidExpired', { entry: 'ads.example' }))
    expect(activityText(coded(0, 'allowlist.forbid-lifted', { domain: 'ads.example', scope: 'work' }, 'stored'), tr))
      .toBe(say('forbidLifted', { entry: 'ads.example' }))
    expect(activityText(coded(0, 'allowlist.entry-forbidden', { domain: 'ads.example', scope: 'work' }, 'stored'), tr))
      .toBe(say('entryForbidden', { entry: 'ads.example' }))
  })

  it('words VM variables with their values, all of them with replace, and the names removed', () => {
    const say = (key: string, values: Record<string, string>) => `activity.actions.${key} ${JSON.stringify(values)}`
    expect(activityText(coded(0, 'set-env', { env: 'A=1, B=x y' }, 'stored'), tr)).toBe(say('setEnv', { env: 'A=1, B=x y' }))
    expect(activityText(coded(0, 'set-env', { env: 'A=1', replace: 'true' }, 'stored'), tr)).toBe(say('replaceEnv', { env: 'A=1' }))
    expect(activityText(coded(0, 'set-env', { replace: 'true' }, 'stored'), tr)).toBe('activity.actions.clearEnv')
    expect(activityText(coded(0, 'set-env', {}, 'Set VM variables'), tr)).toBe('Set VM variables')
    expect(activityText(coded(0, 'unset-env', { names: 'A, B' }, 'stored'), tr)).toBe(say('unsetEnv', { names: 'A, B' }))
    // a refusal adds its translated error
    const refused = coded(0, 'set-env', { env: 'NODE_OPTIONS=' }, 'stored',
      { outcome: 'failed', error: 'env_name_reserved', error_params: { name: 'NODE_OPTIONS' } })
    expect(activityText(refused, tr)).toBe(`${say('setEnv', { env: 'NODE_OPTIONS=' })}: errors.env_name_reserved {"field":"","name":"NODE_OPTIONS"}`)
  })

  it('words a build VM without enough memory with the Host\'s free memory, or without it when it is unknown', () => {
    const failed = (error_params: Record<string, string>) => coded(0, 'build.failed', { image: 'base', build: '20261109-120000' }, 'stored',
      { vm: null, outcome: 'failed', error: 'build_vm_memory', error_params })
    const sentence = activityText(coded(0, 'build.failed', { image: 'base', build: '20261109-120000' }, 'stored', { vm: null }), tr)
    expect(activityText(failed({ needed_mib: '8192', available_mib: '4096' }), tr))
      .toBe(`${sentence}: errors.build_vm_memory {"field":"","needed_mib":"8192","available_mib":"4096"}`)
    expect(activityText(failed({ needed_mib: '8192' }), tr))
      .toBe(`${sentence}: errors.build_vm_memory_unknown {"field":"","needed_mib":"8192"}`)
  })

  it('words a secret by its name only', () => {
    const say = (key: string, values: Record<string, string>) => `activity.actions.${key} ${JSON.stringify(values)}`
    expect(activityText(coded(0, 'set-secret', { name: 'API_KEY' }, 'stored'), tr)).toBe(say('setSecret', { name: 'API_KEY' }))
    expect(activityText(coded(0, 'set-secret', {}, 'stored'), tr)).toBe('activity.actions.setSecretAny')
    expect(activityText(coded(0, 'unset-secret', { name: 'API_KEY' }, 'stored'), tr)).toBe(say('unsetSecret', { name: 'API_KEY' }))
    expect(activityText(coded(0, 'unset-secret', {}, 'stored'), tr)).toBe('activity.actions.unsetSecretAny')
    const refused = coded(0, 'set-secret', { name: 'PATH' }, 'stored',
      { outcome: 'failed', error: 'secret_name_reserved', error_params: { name: 'PATH' } })
    expect(activityText(refused, tr)).toBe(`${say('setSecret', { name: 'PATH' })}: errors.secret_name_reserved {"field":"","name":"PATH"}`)
  })

  it('words a Pause by an Alert with its destination and Signals, and one that failed (#11)', () => {
    const paused = coded(0, 'alert.paused', { domain: 'upload.exfil.example', signals: 'exfil, young' },
      'Paused for an Alert: upload.exfil.example [exfil,young]', { kind: 'alert', actor: 'alert-watch' })
    expect(activityText(paused, tr)).toBe(`activity.actions.alertPaused ${JSON.stringify({
      domain: 'upload.exfil.example', signals: 'signals.names.exfil, signals.names.young' })}`)
    const failed = { ...paused, outcome: 'failed', error: 'action_failed', description: 'Pause for an Alert failed: x: virsh' }
    // the generic code: agentbox's own message says more
    expect(activityText(failed, tr)).toBe('Pause for an Alert failed: x: virsh')
    expect(activityText({ ...failed, error: 'unexpected_error' }, tr)).toContain('activity.actions.alertPauseFailed')
    expect(activityText({ ...paused, params: {} }, tr)).toBe(paused.description)
  })

  it('words one removed Container image in the singular', () => {
    const one = coded(0, 'container-image-cleanup.removed', { removed: '1', freed_bytes: '1048576', days: '7' }, 'stored')
    expect(activityText(one, tr)).toContain('activity.actions.cleanupRemovedOne')
    expect(activityText({ ...one, params: { ...one.params, removed: '2' } }, tr)).toContain('activity.actions.cleanupRemoved ')
  })

  it('words each step of the Maintenance window, done or failed', () => {
    for (const [action, key] of [['maintenance.feeds', 'maintenanceFeeds'], ['maintenance.versions', 'maintenanceVersions'],
      ['maintenance.rebuild', 'maintenanceRebuild'], ['maintenance.reset-check', 'maintenanceResetCheck']]) {
      expect(activityText(coded(0, action!, {}, 'stored'), tr)).toBe(`activity.actions.${key}`)
      const failed = coded(0, action!, {}, 'Maintenance window: x failed: disk full', { outcome: 'failed', error: 'unexpected_error' })
      expect(activityText(failed, tr)).toBe(`activity.actions.${key}Failed: errors.unexpected_error {"field":""}`)
      // what failed, in agentbox's words (the generic code)
      expect(activityText({ ...failed, error: 'action_failed' }, tr)).toBe('Maintenance window: x failed: disk full')
    }
  })

  it('words a device that paired with Orca or is gone, by its name or without one, never without its ID', () => {
    const say = (key: string, values: Record<string, string | undefined>) => `activity.actions.${key} ${JSON.stringify(values)}`
    const added = (params: Record<string, string>) => activityText(coded(0, 'pairing.device-added', params, 'stored',
      { kind: 'pairing', actor: 'watch' }), tr)
    const removed = (params: Record<string, string>) => activityText(coded(0, 'pairing.device-removed', params, 'stored',
      { kind: 'pairing', actor: 'watch' }), tr)
    expect(added({ id: 'laptop-1', name: 'ThinkPad', scope: 'mobile' }))
      .toBe(say('deviceAdded', { id: 'laptop-1', name: 'ThinkPad', scope: 'vm.pair.scopeMobile' }))
    expect(added({ id: 'tablet-1', scope: 'runtime' })).toBe(say('deviceAddedUnnamed', { id: 'tablet-1', scope: 'vm.pair.scopeRuntime' }))
    expect(removed({ id: 'phone-1', name: 'Pixel', scope: 'mobile' }))
      .toBe(say('deviceRemoved', { id: 'phone-1', name: 'Pixel', scope: 'vm.pair.scopeMobile' }))
    expect(removed({ id: 'phone-1', scope: 'mobile' })).toBe(say('deviceRemovedUnnamed', { id: 'phone-1', scope: 'vm.pair.scopeMobile' }))
    expect(added({ name: 'ThinkPad', scope: 'mobile' })).toBe('stored')
  })

  it('words a window that ran already in its turn', () => {
    expect(activityText(coded(0, 'maintenance.skipped', { reason: 'already-ran', time: '02:00' }, 'stored'), tr))
      .toBe('activity.actions.maintenanceSkipped {"time":"02:00"}')
    // a reason this UI does not know, or without the time: the stored text
    expect(activityText(coded(0, 'maintenance.skipped', { reason: 'made-up', time: '02:00' }, 'stored'), tr)).toBe('stored')
    expect(activityText(coded(0, 'maintenance.skipped', { reason: 'already-ran' }, 'stored'), tr)).toBe('stored')
  })

  it('keeps it when a parameter the sentence needs is missing or not text', () => {
    expect(activityText(coded(0, 'open-web', {}, 'Open web for x minutes'), tr)).toBe('Open web for x minutes')
    const odd = { ...coded(0, 'focus', {}, 'Focus on 5'), params: { target: 5 } as unknown as Record<string, string> }
    expect(activityText(odd, tr)).toBe('Focus on 5')
    expect(activityText({ ...coded(0, 'start', {}, 'Start'), params: undefined }, tr)).toBe('activity.actions.start')
  })

  it('adds a failure\'s translated error, or keeps the stored text for an error it does not know', () => {
    const failed = coded(0, 'pause', {}, 'Pause: x', { outcome: 'failed', error: 'vm_paused', error_params: { vm: 'work' } })
    expect(activityText(failed, tr)).toBe('activity.actions.pause: errors.vm_paused {"field":"","vm":"work"}')
    expect(activityText({ ...failed, error: 'made_up_code' }, tr)).toBe('Pause: x')
    // the generic code: agentbox's own message
    expect(activityText({ ...failed, error: 'action_failed' }, tr)).toBe('Pause: x')
    // a failure without an error code is the sentence, with what failed when agentbox said it;
    // an error only counts on a failure
    expect(activityText({ ...failed, error: undefined }, tr)).toBe('activity.actions.pause')
    expect(activityText({ ...failed, error: undefined, params: { message: 'disk full' } }, tr))
      .toBe('activity.actions.pause: disk full')
    expect(activityText({ ...failed, outcome: 'ok' }, tr)).toBe('activity.actions.pause')
  })
})

describe('the Workflow grant in Activity (ADR 0027)', () => {
  /** a translator over a locale's messages: dotted keys, `{name}` filled in (enough for these) */
  function translator(messages: object, locale: string): Translator {
    const find = (key: string): unknown => key.split('.').reduce<unknown>(
      (o, k) => (o && typeof o === 'object' ? (o as Record<string, unknown>)[k] : undefined), messages)
    return {
      te: key => typeof find(key) === 'string',
      t: (key, values = {}) => String(find(key)).replace(/\{(\w+)\}/g, (_, n: string) => String(values[n])),
      locale,
    }
  }
  const EN = translator(en, 'en')
  const DE = translator(de, 'de')
  const grant = (params: Record<string, string>, over: Partial<ActivityEntry> = {}) =>
    coded(0, 'allow-workflows', params, 'stored', { kind: 'credentials', actor: 'owner', ...over })

  it('words setting a grant from its repository and minutes, and what it has of them', () => {
    expect(activityText(grant({ repository: 'likt0r/askos', minutes: '5' }), EN)).toBe('Allow workflow changes in likt0r/askos for 5 minutes')
    expect(activityText(grant({ repository: 'likt0r/askos', minutes: '15' }), DE)).toBe('Workflow-Änderungen in likt0r/askos für 15 Minuten freigeben')
    // a repository or minutes the command refused are not in the entry
    expect(activityText(grant({ repository: 'likt0r/askos' }), EN)).toBe('Allow workflow changes in likt0r/askos')
    expect(activityText(grant({ minutes: '90' }), DE)).toBe('Workflow-Änderungen für 90 Minuten freigeben')
    expect(activityText(grant({}), EN)).toBe('Allow workflow changes')
  })

  it('adds the reason a grant was refused', () => {
    const refused = grant({ repository: 'evil/repo', minutes: '5' }, { outcome: 'failed', error: 'owner_not_allowed', error_params: { vm: 'work', owner: 'evil' } })
    expect(activityText(refused, EN)).toBe('Allow workflow changes in evil/repo for 5 minutes: The repository\'s owner is not one of this VM\'s GitHub owners.')
    const long = grant({ repository: 'likt0r/askos', minutes: '90' }, { outcome: 'failed', error: 'invalid_workflow_minutes', error_params: { value: '90', longest: '60' } })
    expect(activityText(long, DE)).toBe('Workflow-Änderungen in likt0r/askos für 90 Minuten freigeben: Eine Workflow-Freigabe dauert 1 bis 60 Minuten.')
  })

  it('words ending a grant', () => {
    expect(activityText(coded(0, 'end-workflows', {}, 'stored', { kind: 'credentials' }), EN)).toBe('End the Workflow grant')
    expect(activityText(coded(0, 'end-workflows', {}, 'stored', { kind: 'credentials' }), DE)).toBe('Workflow-Freigabe beenden')
  })

  it('marks a GitHub token that may change workflows', () => {
    const token = (params: Record<string, string>, tr: Translator) => activityText(coded(0, 'github.token', params, 'stored', { kind: 'github' }), tr)
    expect(token({ repository: 'a/b', app_id: '7', workflows: 'true' }, EN)).toBe('GitHub token for a/b (App ID 7), may change workflows')
    expect(token({ repository: 'a/b', workflows: 'true' }, DE)).toBe('GitHub-Token für a/b, darf Workflows ändern')
    expect(token({ repository: 'a/b', app_id: '7', workflows: 'false' }, EN)).toBe('GitHub token for a/b (App ID 7)')
    expect(token({ repository: 'a/b', app_id: '7' }, EN)).toBe('GitHub token for a/b (App ID 7)')
  })
})
