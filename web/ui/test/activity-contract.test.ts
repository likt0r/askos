// The contract between the Activity entries the package records and the words the Control Room
// gives them (#246, ADR 0012). test/fixtures/activity-entries.json holds real entries, one per form
// (action, outcome, error code, the names of the parameters), as `agentbox activity --json` hands
// them over; tests/test_activity_contract.py writes it and fails when the package records other
// forms. Here every one of them is worded from its parameters, in English and German.
import { describe, expect, it } from 'vitest'
import { createI18n } from 'vue-i18n'
import en from '../i18n/locales/en'
import de from '../i18n/locales/de'
import { activityText, SENTENCES } from '~/utils/activity'
import type { ActivityEntry, Translator } from '~/utils/activity'
import entries from './fixtures/activity-entries.json'

const ENTRIES = entries as unknown as ActivityEntry[]

/** Parameters an entry carries that its words leave out, by action, and why. */
const NOT_WORDED: Record<string, Record<string, string>> = {
  'build.automatic': { reason: 'always update: the sentence says automatic update' },
  'build.skipped': { reason: 'always update: the sentence says automatic update' },
  'build.unneeded': { reason: 'always update: the sentence says update' },
  'build.ok': { recipe_sha256: 'the digest of the Recipe the Build ran, not shown in the timeline' },
  'build.rejected': { recipe_sha256: 'the digest of the Recipe the Build ran, not shown in the timeline' },
  'recipe.set': { sha256: 'a failure names the Recipe without its digest' },
  'recipe.remove': { sha256: 'a failure names the Recipe without its digest' },
  'claude.request': { request_id: "Anthropic's request id, for a support case, not shown in the timeline" },
  'claude.refused': { method: 'the reason says what the route forwards', path: 'the reason says what the route forwards' },
  'container-image-cleanup.removed': { days: 'the Setting of the VM, not shown in the timeline' },
  'container-image-cleanup.failed': { days: 'the Setting of the VM, not shown in the timeline' },
  'github.error': { repository: 'the same as request, which the sentence names' },
  'github.token': { expires: 'when the token ends, not shown in the timeline' },
  'reset.failed': { reason: 'always error: the sentence says the Reset failed' },
}

/** Forms worded with agentbox's stored text on purpose, by action and error code: the arguments
 * were refused before its description could name them, or the sentence needs a parameter the
 * failure does not have. */
const STORED: Record<string, string> = {
  'allow invalid_domain': 'no domain',
  'allow vm_not_found': 'no VM',
  'forbid invalid_argument': 'no domain',
  'build invalid_argument': 'no Image',
  'build invalid_image': 'no Image',
  'set-image invalid_argument': 'no Image',
  'set-image invalid_image': 'no Image',
  'open-web invalid_minutes': 'no minutes',
  'recipe.set invalid_argument': 'no Recipe',
  'recipe.restore image_exists': 'the sentence needs the digest of the restored version, which a refusal has none of',
}

function translator(locale: 'en' | 'de'): Translator {
  const i18n = createI18n({ legacy: false, locale, fallbackLocale: false, messages: { en, de }, missingWarn: false,
    fallbackWarn: false })
  return { t: (key, values) => i18n.global.t(key, values ?? {}), te: key => i18n.global.te(key, locale) }
}

/** The entry's text, and the names of the parameters that wording it read. */
function worded(e: ActivityEntry, tr: Translator): { text: string, read: Set<string> } {
  const read = new Set<string>()
  const params = new Proxy({ ...(e.params ?? {}) }, {
    get(target, name, receiver) {
      if (typeof name === 'string') read.add(name)
      return Reflect.get(target, name, receiver)
    },
  })
  return { text: activityText({ ...e, params }, tr), read }
}

const label = (e: ActivityEntry) => `${e.code} ${e.outcome}${e.error ? ` ${e.error}` : ''} {${Object.keys(e.params ?? {}).join(', ')}}`

describe('Activity entries the package records', () => {
  it('are there, one per form', () => {
    expect(ENTRIES.length).toBeGreaterThan(100)
    expect(ENTRIES.every(e => typeof e.code === 'string')).toBe(true)
  })

  it('each have a sentence', () => {
    expect(ENTRIES.filter(e => !SENTENCES[e.code!]).map(label)).toEqual([])
  })

  it('leave out only parameters and forms that are there', () => {
    // an exception that no entry needs any more goes
    const forms = new Set(ENTRIES.map(e => `${e.code} ${e.error}`))
    expect(Object.keys(STORED).filter(k => !forms.has(k))).toEqual([])
    const carried = new Set(ENTRIES.flatMap(e => Object.keys(e.params ?? {}).map(n => `${e.code} ${n}`)))
    expect(Object.entries(NOT_WORDED).flatMap(([code, names]) => Object.keys(names).map(n => `${code} ${n}`))
      .filter(k => !carried.has(k))).toEqual([])
  })

  for (const locale of ['en', 'de'] as const) {
    const tr = translator(locale)

    it(`are worded from their parameters, not from the stored text (${locale})`, () => {
      // the sentence itself: activityText shows the stored text on purpose for a generic or unknown error code
      const missing = ENTRIES.filter(e => !STORED[`${e.code} ${e.error}`] && !SENTENCES[e.code!]?.(e.params ?? {}, tr, e))
        .map(label)
      expect(missing).toEqual([])
    })

    it(`read every parameter they carry (${locale})`, () => {
      const unread = ENTRIES.filter(e => !STORED[`${e.code} ${e.error}`]).flatMap((e) => {
        const { read } = worded(e, tr)
        const left = Object.keys(e.params ?? {}).filter(n => !read.has(n) && !NOT_WORDED[e.code!]?.[n])
        return left.length ? [`${label(e)}: ${left.join(', ')}`] : []
      })
      expect(unread).toEqual([])
    })

    it(`leave no key or placeholder untranslated (${locale})`, () => {
      const broken = ENTRIES.filter(e => /\{|\}|(^|\s)(activity|errors|allowlist)\.[a-zA-Z]/.test(worded(e, tr).text))
        .map(e => `${label(e)}: ${worded(e, tr).text}`)
      expect(broken).toEqual([])
    })
  }
})
