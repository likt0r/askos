// The contract between the Activity entries the package records and the words the Control Room
// gives them (#246, ADR 0012). test/fixtures/activity-entries.json holds real entries, one per form
// (action, outcome, error code, the parameters with the values words choose from), as `agentbox activity --json` hands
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

/** Parameters an entry carries that its words leave out, by action and outcome, and why. */
const NOT_WORDED: Record<string, Record<string, string>> = {
  'build.automatic ok': { reason: 'always update: the sentence says automatic update' },
  'build.automatic failed': { reason: 'always update: the sentence says automatic update' },
  'build.skipped ok': { reason: 'always update: the sentence says automatic update' },
  'build.unneeded ok': { reason: 'always update: the sentence says update' },
  'build.ok ok': { recipe_sha256: 'the digest of the Recipe the Build ran, not shown in the timeline' },
  'build.rejected failed': { recipe_sha256: 'the digest of the Recipe the Build ran, not shown in the timeline' },
  'recipe.set failed': { sha256: 'a failure names the Recipe without its digest' },
  'recipe.remove failed': { sha256: 'a failure names the Recipe without its digest' },
  'claude.request ok': { request_id: "Anthropic's request id, for a support case, not shown in the timeline" },
  'claude.request failed': { request_id: "Anthropic's request id, for a support case, not shown in the timeline" },
  'claude.refused failed': { method: 'the reason says what the route forwards', path: 'the reason says what the route forwards' },
  'container-image-cleanup.removed ok': { days: 'the Setting of the VM, not shown in the timeline' },
  'container-image-cleanup.failed failed': { days: 'the Setting of the VM, not shown in the timeline' },
  'github.error failed': { repository: 'the same as request, which the sentence names' },
  'github.refused failed': { repository: 'the same as request, which the sentence names' },
  'github.token ok': { expires: 'when the token ends, not shown in the timeline',
    app_id: 'the GitHub App that issued it, not shown in the timeline' },
  'reset.failed failed': { reason: 'always error: the sentence says the Reset failed' },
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

type Locale = 'en' | 'de'
const MESSAGES = { en, de } as Record<Locale, Record<string, unknown>>

function translator(locale: Locale): Translator {
  const i18n = createI18n({ legacy: false, locale, fallbackLocale: false, messages: { en, de }, missingWarn: false,
    fallbackWarn: false })
  return { t: (key, values) => i18n.global.t(key, values ?? {}), te: key => i18n.global.te(key, locale) }
}

/** The named placeholders of a message (`{name}`), none for a key it does not have. */
function placeholders(key: string, locale: Locale): string[] {
  const message = key.split('.').reduce<unknown>((at, part) => (at as Record<string, unknown> | undefined)?.[part],
    MESSAGES[locale])
  return typeof message === 'string' ? [...message.matchAll(/\{\s*(\w+)\s*\}/g)].map(m => m[1]!) : []
}

/** The entry's text; the names of the parameters wording it read (passing all of them to a message
 * reads those it names); and the placeholders of a message it used that got no value (shown blank). */
function worded(e: ActivityEntry, tr: Translator, locale: Locale): { text: string, read: Set<string>, blank: string[] } {
  const read = new Set<string>()
  const blank: string[] = []
  const raw = { ...(e.params ?? {}) }
  let inside = false
  const params = new Proxy(raw, {
    get(target, name, receiver) {
      if (typeof name === 'string' && !inside) read.add(name)
      return Reflect.get(target, name, receiver)
    },
  })
  const tracked: Translator = {
    te: tr.te,
    t: (key, values) => {
      inside = true
      try {
        return tr.t(key, values)
      } finally {
        inside = false
        const given = (values === params ? raw : values ?? {}) as Record<string, unknown>
        for (const name of placeholders(key, locale)) {
          if (values === params && name in raw) read.add(name)
          if (given[name] === undefined) blank.push(`${key} {${name}}`)
        }
      }
    },
  }
  return { text: activityText({ ...e, params }, tracked), read, blank }
}

/** An entry its sentence does not word, on purpose (STORED). */
const EN = translator('en')
const onPurpose = (e: ActivityEntry) => !!STORED[`${e.code} ${e.error}`] && !SENTENCES[e.code!]?.(e.params ?? {}, EN, e)

const label = (e: ActivityEntry) => `${e.code} ${e.outcome}${e.error ? ` ${e.error}` : ''} {${Object.keys(e.params ?? {}).join(', ')}}`

describe('Activity entries the package records', () => {
  it('are there, one per form', () => {
    expect(ENTRIES.length).toBeGreaterThan(100)
    expect(ENTRIES.every(e => typeof e.code === 'string')).toBe(true)
  })

  it('each have a sentence', () => {
    expect(ENTRIES.filter(e => !SENTENCES[e.code!]).map(label)).toEqual([])
  })

  it('leave out only what is still left out', () => {
    // an exception no entry needs any more goes
    const tr = translator('en')
    const stored = new Set(ENTRIES.filter(e => !SENTENCES[e.code!]?.(e.params ?? {}, tr, e)).map(e => `${e.code} ${e.error}`))
    expect(Object.keys(STORED).filter(k => !stored.has(k))).toEqual([])
    const unread = new Set(ENTRIES.filter(e => !onPurpose(e)).flatMap((e) => {
      const { read } = worded(e, tr, 'en')
      return Object.keys(e.params ?? {}).filter(n => !read.has(n)).map(n => `${e.code} ${e.outcome} ${n}`)
    }))
    expect(Object.entries(NOT_WORDED).flatMap(([form, names]) => Object.keys(names).map(n => `${form} ${n}`))
      .filter(k => !unread.has(k))).toEqual([])
  })

  for (const locale of ['en', 'de'] as const) {
    const tr = translator(locale)

    it(`are worded from their parameters, not from the stored text (${locale})`, () => {
      // the sentence itself: activityText shows the stored text on purpose for a generic or unknown error code
      const missing = ENTRIES.filter(e => !onPurpose(e) && !SENTENCES[e.code!]?.(e.params ?? {}, tr, e))
        .map(label)
      expect(missing).toEqual([])
    })

    it(`translate the error code of a failure (${locale})`, () => {
      // activityText shows the stored text for a failure whose code it cannot translate
      const stored = ENTRIES.filter(e => e.outcome === 'failed' && e.error && e.error !== 'action_failed'
        && !onPurpose(e) && activityText(e, tr) === e.description).map(label)
      expect(stored).toEqual([])
    })

    it(`read every parameter they carry (${locale})`, () => {
      const unread = ENTRIES.filter(e => !onPurpose(e)).flatMap((e) => {
        const { read } = worded(e, tr, locale)
        const left = Object.keys(e.params ?? {}).filter(n => !read.has(n) && !NOT_WORDED[`${e.code} ${e.outcome}`]?.[n])
        return left.length ? [`${label(e)}: ${left.join(', ')}`] : []
      })
      expect(unread).toEqual([])
    })

    it(`give every placeholder of their messages a value, an error's parameters too (${locale})`, () => {
      // vue-i18n shows a placeholder without a value as nothing: a parameter renamed on either side
      const blank = ENTRIES.flatMap((e) => {
        const { blank } = worded(e, tr, locale)
        return blank.length ? [`${label(e)}: ${blank.join(', ')}`] : []
      })
      expect(blank).toEqual([])
    })

    it(`leave no key or placeholder untranslated (${locale})`, () => {
      const broken = ENTRIES.filter(e => /\{|\}|(^|\s)(activity|errors|allowlist)\.[a-zA-Z]/.test(worded(e, tr, locale).text))
        .map(e => `${label(e)}: ${worded(e, tr, locale).text}`)
      expect(broken).toEqual([])
    })
  }
})
