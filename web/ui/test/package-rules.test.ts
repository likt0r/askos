// The package's rules the UI copies (#246), checked against the package's own verdicts on sample
// values: test/fixtures/package-rules.json, written by tests/test_activity_contract.py from
// registry.NAME, registry.reserved, credentials.OWNER and list_records.specificity.
import { describe, expect, it } from 'vitest'
import { forbidWins, looksLikeGithubOwner } from '~/utils/access'
import { RESOURCE_NAMES } from '~/utils/resources'
import type { AllowlistEntry, ForbidEntry } from '~/utils/access'
import { GITHUB_OWNER, nameProblem, RESERVED_NAMES, VM_NAME } from '~/utils/vmRules'
import rules from './fixtures/package-rules.json'
import entries from './fixtures/activity-entries.json'

describe("the package's rules in the UI", () => {
  it('VM names: the same form and the same reserved words', () => {
    for (const [name, verdict] of Object.entries(rules.vm_names)) {
      expect(VM_NAME.test(name), name).toBe(verdict.valid)
      if (verdict.valid) expect(nameProblem(name, []) === 'reserved', name).toBe(verdict.reserved)
    }
    expect([...RESERVED_NAMES].sort()).toEqual(rules.reserved)
  })

  it('GitHub owners: the same form, in the VM views and the owners dialog', () => {
    for (const [owner, valid] of Object.entries(rules.github_owners)) {
      expect(GITHUB_OWNER.test(owner), owner).toBe(valid)
      expect(looksLikeGithubOwner(owner), `the owners dialog: ${owner}`).toBe(valid)
    }
  })

  it('what an Activity entry makes stale: only names of resources the UI has (#219)', () => {
    // agentbox/stale.py: the names an entry may give, and those the real entries give
    expect(rules.stale.resources.filter(n => !(RESOURCE_NAMES as string[]).includes(n))).toEqual([])
    const given = new Set((entries as { stale?: string[] }[]).flatMap(e => e.stale ?? []))
    expect([...given].filter(n => !rules.stale.resources.includes(n))).toEqual([])
    expect(given.size).toBeGreaterThan(5)
  })

  it('an Allowlist entry beats a Forbid only when it is more specific (ADR 0024)', () => {
    for (const c of rules.specificity) {
      const entry = { ...c.entry, expires: null } as AllowlistEntry
      const forbid = { ...c.forbid, expires: null } as ForbidEntry
      // a host both cover: the longer of the two domains
      const host = c.entry.domain.length > c.forbid.domain.length ? c.entry.domain : c.forbid.domain
      if (!host.endsWith(c.forbid.domain) || !host.endsWith(c.entry.domain)) continue
      expect(forbidWins(host, [entry], [forbid], 0), JSON.stringify(c)).toBe(c.entry_wins ? undefined : forbid)
    }
  })
})
