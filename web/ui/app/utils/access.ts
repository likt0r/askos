// Types and helpers of the Allowlist, Watchlist and credential views (docs/control-room-api.md:
// Allowlist, Watchlist, GitHub App; the VM's blocked list, Alerts and GitHub tokens).
import type { Translator } from './activity'
import { GITHUB_OWNER } from './vmRules'

/** What an entry of a list stands for: a domain (with its subdomains), or the pattern of a
 * Regex entry (ADR 0013), matched against the whole host name; the other is null. */
export interface Target {
  domain: string | null
  regex: string | null
  /** why the rules refuse a stored pattern (agentbox's English text): it counts as nothing until removed */
  refused?: string | null
}

/** An Allowlist entry as `GET /allowlist` returns it (times in epoch seconds). */
export interface AllowlistEntry extends Target {
  /** `all` or a VM's name */
  scope: string
  expires: number | null
  note: string
  added_by: string
  added: number
  expired: boolean
  remaining: number | null
  uses_24h: number | null
  /** in the answer to adding, extending or making it permanent: the VMs whose more specific Forbid
   * still wins over it (ADR 0024) */
  forbidden_for?: { vm: string, domain: string }[]
}

/** Durations of a new entry; `permanent` has no expiry. */
export const ENTRY_DURATIONS = ['15min', '1h', '8h', '7d', 'permanent'] as const
export type EntryDuration = typeof ENTRY_DURATIONS[number]
/** What a temporary entry can be extended by. */
export const EXTEND_DURATIONS = ['15min', '1h', '8h', '7d'] as const

/** The value of an entry, as shown: its domain or its pattern, verbatim. */
export function entryValue(e: Partial<Target>): string {
  return e.regex ?? e.domain ?? ''
}

/** The API path of an entry of a list under `base`, with an action after it: `<base>/<domain>/<action>`,
 * or for a Regex entry `<base>/regex/<action>?regex=<pattern>` (docs/control-room-api.md). */
export function entryPath(base: string, e: Partial<Target>, action = ''): string {
  const tail = action ? `/${action}` : ''
  return e.regex != null
    ? `${base}/regex${tail}?regex=${encodeURIComponent(e.regex)}`
    : `${base}/${encodeURIComponent(e.domain ?? '')}${tail}`
}

/** The API path of an Allowlist entry (`/allowlist/<scope>/<domain>`, or its pattern under `/regex`). */
export function allowlistEntryPath(e: Partial<Target> & { scope: string }, action = ''): string {
  return entryPath(`/allowlist/${encodeURIComponent(e.scope)}`, e, action)
}

/** A value as one word of a shell command shown for the Host: as it is, or in single quotes. */
export function shellWord(v: string): string {
  return /^[A-Za-z0-9._:/@%+=,-]+$/.test(v) ? v : `'${v.replace(/'/g, `'\\''`)}'`
}

/** What a command shown for the Host takes for an entry: the domain, or `--regex='<pattern>'`, in
 * one word with the option, so that a pattern starting with - is never read as an option. */
export function cliTarget(e: Partial<Target>): string {
  return e.regex != null ? `--regex=${shellWord(e.regex)}` : e.domain ?? ''
}

/** The lists that take Regex entries, as `GET /regex/check` names them. */
export type RegexList = 'allowlist' | 'watchlist' | 'legitimate' | 'harmless'

/** A host of the proxy log a regex Allowlist entry would allow (`strong`: it stays blocked). */
export interface RegexPreviewHost {
  host: string
  allowed: number
  blocked: number
  signals: string[]
  strong: boolean
}

/** `GET /regex/check`: the pattern can be an entry of the list; whether the host matches; for
 * the Allowlist what it would allow. */
export interface RegexCheck {
  list: RegexList
  regex: string
  scope: string | null
  matches: Record<string, boolean>
  preview: null | {
    hosts: RegexPreviewHost[]
    more: number
    watchlist_unreadable: string | null
    truncated: boolean
    /** how far back what was read reaches, epoch seconds (the log may have had more lines) */
    reaches_back?: number
    log_unreadable: string | null
  }
}

/** The path of `GET /regex/check`, its query in a fixed order. */
export function regexCheckPath(list: RegexList, pattern: string, host = '', scope?: string): string {
  let q = `list=${list}&regex=${encodeURIComponent(pattern)}`
  if (host) q += `&host=${encodeURIComponent(host)}`
  if (scope) q += `&scope=${encodeURIComponent(scope)}`
  return `/regex/check?${q}`
}

/** Rough check of a pattern before asking the backend (which applies the rules): at most 200
 * printable ASCII characters without spaces. */
export function looksLikePattern(p: string): boolean {
  return /^[\x21-\x7e]{1,200}$/.test(p)
}

/** Seconds an entry still runs at `nowMs`, null when permanent, 0 when expired. */
export function entrySecondsLeft(e: Pick<AllowlistEntry, 'expires'>, nowMs: number): number | null {
  if (e.expires == null) return null
  return Math.max(0, Math.floor(e.expires - nowMs / 1000))
}

/** The domain is covered by an active domain entry (the entry's domain or a subdomain of it).
 * Regex entries are left out: only the proxy matches them, and it also checks the Signals. */
export function coveredBy(domain: string, entries: AllowlistEntry[], nowMs: number): AllowlistEntry | undefined {
  return entries.find(e => e.domain != null && (domain === e.domain || domain.endsWith('.' + e.domain))
    && (e.expires == null || e.expires * 1000 > nowMs))
}

/** A Forbid as `GET /vms/<vm>/forbids` returns it (times in epoch seconds): a domain (with its
 * subdomains) the proxy refuses the VM at once, for a while or for good, unless an Allowlist
 * entry allows it (ADR 0024). */
export interface ForbidEntry {
  domain: string
  /** the VM */
  scope: string
  expires: number | null
  note: string
  added_by: string
  added: number
  expired: boolean
  remaining: number | null
  /** connections the proxy refused for it in the last 24 hours, null when unknown */
  refused_24h: number | null
}

/** The API path of a VM's Forbid (`/vms/<vm>/forbids/<domain>`), with an action after it. */
export function forbidPath(e: Pick<ForbidEntry, 'domain' | 'scope'>, action = ''): string {
  return `/vms/${encodeURIComponent(e.scope)}/forbids/${encodeURIComponent(e.domain)}${action ? `/${action}` : ''}`
}

/** How specific a domain entry or a Forbid that covers a host is (ADR 0024): more labels (a
 * subdomain of the other), then one VM's above all VMs'. */
function rank(e: { domain: string | null, scope: string }): [number, number] {
  return [(e.domain ?? '').split('.').length, e.scope === 'all' ? 0 : 1]
}
const covers = (e: { domain: string | null, expires: number | null }, domain: string, nowMs: number) =>
  e.domain != null && (domain === e.domain || domain.endsWith('.' + e.domain)) && (e.expires == null || e.expires * 1000 > nowMs)
const above = (a: [number, number], b: [number, number]) => a[0] > b[0] || (a[0] === b[0] && a[1] > b[1])

/** The Forbid that wins for the domain, as the proxy decides (ADR 0024): the most specific Forbid in
 * force that covers it, unless an active domain entry is more specific; a full tie goes to the
 * Forbid. Regex entries are left out: a named Forbid is more specific than any pattern. */
export function forbidWins(domain: string, entries: AllowlistEntry[], forbids: ForbidEntry[], nowMs: number): ForbidEntry | undefined {
  const forbid = forbids.filter(f => covers(f, domain, nowMs)).sort((a, b) => rank(b)[0] - rank(a)[0])[0]
  if (!forbid) return undefined
  const beats = entries.some(e => covers(e, domain, nowMs) && above(rank(e), rank(forbid)))
  return beats ? undefined : forbid
}

/** A destination a VM tried to reach and was refused (last 24 hours). */
export interface BlockedDestination {
  domain: string
  count: number
  last: number
  /** the proxy's reason, English */
  reason: string
  /** the reason as a stable code (#69), null for one agentbox does not know */
  code?: string | null
  /** its parameters: `signals` for `suspicious` */
  params?: Record<string, string>
  /** Signals of its last Alert, empty when unremarkable */
  suspicious: string[]
  /** when the newest hold of it ends at the latest (epoch seconds), null when it was not held;
   * a destination only held so far has count 0 */
  held_until?: number | null
}

/** Seconds the proxy may still hold a connection to it, 0 when none is held. */
export function heldFor(r: BlockedDestination, now: number): number {
  return typeof r.held_until === 'number' ? Math.max(0, Math.ceil(r.held_until - now / 1000)) : 0
}

/** A VM's Alerts for one destination (last 24 hours). */
export interface AlertGroup {
  domain: string
  tags: string[]
  count: number
  first: number
  last: number
  seen: boolean
}

/** An Alert group with the VM it belongs to (the Watchlist view lists every VM's). */
export interface VmAlert extends AlertGroup { vm: string }

export interface SignalReport {
  signal: string
  strong: boolean
  /** why it applies, the classifier's English text */
  reason: string
  /** the kind of reason as a stable code, and its parameters (#69) */
  code?: string
  params?: Record<string, string>
  suppressed: boolean
}

export interface FeedState {
  present: boolean
  entries: number | null
  updated: number | null
  attempted: number | null
  error: string | null
  days: number | null
}

/** What needs a look at a Feed: its list is missing, its last fetch failed, or it was not
 * fetched for more than two intervals and an hour (`stale`: the timer may have stopped). */
export function feedProblem(f: FeedState, intervalHours: number | undefined, nowSeconds: number): 'missing' | 'failed' | 'stale' | null {
  if (!f.present) return 'missing'
  if (f.error) return 'failed'
  if (f.updated && nowSeconds - f.updated > 2 * (intervalHours ?? 12) * 3600 + 3600) return 'stale'
  return null
}

/** `GET /watchlist/check?domain=` */
export interface DomainCheck {
  domain: string
  signals: SignalReport[]
  alert: boolean
  strong: boolean
  /** the harmless mark that covers it, or null; a pattern when `harmless_regex` */
  harmless: string | null
  harmless_regex?: boolean
  /** the known legitimate domain that covers it, or null; a pattern (which lifts only weak
   * Signals) when `legitimate_regex` */
  legitimate: string | null
  legitimate_regex?: boolean
  feeds: Record<string, FeedState>
}

/** A Harmless mark as `GET /watchlist/harmless` lists it: a domain, or a pattern. */
export type HarmlessMark = Target

/** An entry of the hand-maintained Watchlist (`added` in epoch seconds). */
export interface WatchlistEntry extends Target {
  category: string
  strong: boolean
  source: string
  note: string
  added: number
  added_by: string
}

/**
 * Whether a Watchlist entry or Legitimate domain was added by someone, so the list shows by whom
 * and when: not those the Release brought to a new Host (`release`), nor those running Hosts took
 * over from their text lists before the records (`migration`).
 */
export function addedByHand(addedBy: string | null): boolean {
  return !!addedBy && addedBy !== 'release' && addedBy !== 'migration'
}

/** Categories of the hand-maintained Watchlist; each becomes the Signal of a hit. All but payload are strong. */
export const WATCHLIST_CATEGORIES = ['exfil', 'c2', 'tunnel', 'paste', 'phishing', 'blockchain', 'payload'] as const

/** A Legitimate domain as `GET /watchlist/legitimate` returns it; built-in ones have no `added`. */
export interface LegitimateDomain extends Target {
  note: string
  added: number | null
  added_by: string | null
  builtin: boolean
}

/** `GET /watchlist`; while the hand-maintained Watchlist cannot be read, `unreadable` says why and `entries` is empty */
export interface Watchlist {
  entries: WatchlistEntry[]
  unreadable: string | null
  feeds: Record<string, FeedState>
  feed_interval_hours: number
  young_domain_days: number
}

/** `GET /vms/<vm>/github-tokens` */
export interface GithubTokens {
  vm: string
  repositories: { repository: string, tokens: number, last_token: string | null, refused: number, last_refused: string | null }[]
  /** `reason`: why it was refused, English; `workflows`: an issued token that may change workflows (a Workflow grant); `reason_code`: the same as a stable code, `reason_params` its parameters (#69) */
  requests: { time: string, outcome: 'issued' | 'refused' | 'error', repository: string | null, request: string | null, reason: string | null, reason_code?: string | null, reason_params?: Record<string, string>, expires_at: string | null, workflows?: boolean }[]
  truncated: boolean
  retention_days: number
}

export interface GithubApp {
  id: number
  slug: string | null
  name: string | null
  owner: string | null
  html_url: string | null
  install_url: string | null
  installations: { id: number | null, account: string | null, type: string | null, repository_selection: string | null, suspended: boolean, html_url: string | null, vms: string[] }[]
  /** why this App could not be asked (its key, GitHub's answer for it); the other Apps are still listed */
  error: { error: string, message: string, params?: Record<string, unknown> } | null
}

/** `GET /github-app`: every App on the Host, ascending by App ID (askos#25) */
export interface GithubAppOverview {
  apps: GithubApp[]
  /** GitHub owners of VMs that no App is installed on */
  missing: { owner: string, vms: string[] }[]
  /** no App is set up (the Host answers `github_app_missing`, read as this state) */
  none?: boolean
}

// --- reasons in the UI language (#69) ----------------------------------------------------------
// agentbox gives a reason a stable code and its parameters next to its English text; the UI words
// the codes it knows and shows the English text for the others, and when a parameter is missing.

type Params = Record<string, string>

const filled = (p: Params, names: string[]) => names.every(n => typeof p[n] === 'string' && p[n] !== '')
const paramsOf = (p: unknown): Params => (p && typeof p === 'object' ? p as Params : {})

/** The parameters each code of a Signal's reason needs (proxy/agentbox-suspicious explain). */
export const SIGNAL_REASONS: Record<string, string[]> = {
  'metadata': [],
  'raw-ip': [],
  'watchlist': ['domain'],
  'watchlist-regex': ['pattern'],
  'threat-feed': ['domain'],
  'young-feed': ['domain'],
  'brand': ['brand', 'domain'],
  'typo': ['target', 'distance'],
  'tld': ['tld'],
  'random-label': ['label'],
  'many-labels': [],
  'blockchain-pattern': [],
}

/** A Signal's name in the UI language, or the name itself for one the UI does not know. */
export function signalName(signal: string, tr: Translator): string {
  return tr.te(`signals.names.${signal}`) ? tr.t(`signals.names.${signal}`) : signal
}

/** Why a Signal applies, in the UI language; the classifier's English text for an unknown Signal
 * or code, or without the parameters the code needs. */
export function signalReason(s: SignalReport, tr: Translator): string {
  const p = paramsOf(s.params)
  const needs = s.code ? SIGNAL_REASONS[s.code] : undefined
  if (!needs || !tr.te(`signals.names.${s.signal}`) || !filled(p, needs)) return s.reason
  const key = s.code === 'watchlist' && filled(p, ['source']) ? 'watchlistSource'
    : s.code === 'watchlist-regex' && filled(p, ['source']) ? 'watchlistRegexSource' : s.code!
  return tr.t(`signals.reasons.${key}`, p)
}

/** The reasons of a blocked row that names the VM's own address, not a destination: the proxy
 * took no destination from the connection, so there is nothing to allow. */
export const CLIENT_REASONS = ['not-tls', 'no-server-name']

/** Whether a blocked row is a destination an Allowlist entry could allow. */
export function allowable(r: BlockedDestination): boolean {
  return !r.code || !CLIENT_REASONS.includes(r.code)
}

/** Why the proxy blocked a destination, in the UI language; else its English reason. */
export function blockedReason(r: BlockedDestination, tr: Translator): string {
  const key = `webTab.blocked.reasons.${r.code}`
  if (!r.code || !tr.te(key)) return r.reason
  if (r.code !== 'suspicious') return tr.t(key)
  const p = paramsOf(r.params)
  if (!filled(p, ['signals'])) return r.reason
  return tr.t(key, { signals: p.signals!.split(', ').map(s => signalName(s, tr)).join(', ') })
}

/** The parameters each reason of the token service needs (github-app/agentbox-gh-tokend). */
export const TOKEN_REASONS: Record<string, string[]> = {
  'invalid-request': [],
  'vm-not-registered': [],
  'owner-not-allowed': [],
  'not-installed': [],
  'github-status': ['status'],
  'app-key': ['app_id'],
  'workflows-not-granted': ['app_id'],
}

/** Why the token service refused, in the UI language from its code and parameters; null for a
 * code it does not know or a missing parameter. A refusal that stopped at one of several GitHub
 * Apps names it (`app_id`, askos#25) where the reason has a wording for that. */
export function refusalText(code: string | null | undefined, params: unknown, tr: Translator): string | null {
  const p = paramsOf(params)
  const needs = code ? TOKEN_REASONS[code] : undefined
  if (!needs || !filled(p, needs)) return null
  const withApp = `access.tokens.reasonsWithApp.${code}`
  if (filled(p, ['app_id']) && tr.te(withApp)) return tr.t(withApp, p)
  const key = `access.tokens.reasons.${code}`
  return tr.te(key) ? tr.t(key, p) : null
}

/** Why the token service refused a request, in the UI language; else its English text. */
export function tokenReason(r: GithubTokens['requests'][number], tr: Translator): string | null {
  return refusalText(r.reason_code, r.reason_params, tr) ?? r.reason
}

/** A domain as the API takes it: trimmed, lowercase, without a scheme, path or trailing dot. */
export function normalizeDomain(input: string): string {
  let d = input.trim().toLowerCase()
  d = d.replace(/^[a-z][a-z0-9+.-]*:\/\//, '')
  d = d.split(/[/?#]/)[0] ?? ''
  d = d.replace(/:\d+$/, '').replace(/\.$/, '')
  return d
}

/** Rough check before asking the backend (which checks for real). */
export function looksLikeDomain(d: string): boolean {
  return /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/.test(d)
}

/** GitHub owner names (account or organisation): the rule of vmRules.ts. */
export function looksLikeGithubOwner(name: string): boolean {
  return GITHUB_OWNER.test(name)
}

/** A repository as `owner/repo`: the rule of the Control Room and agentbox/workflow_grant.py
 * (REPOSITORY), which check it for real. */
export const GITHUB_REPOSITORY = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9._-]{1,100}$/

/** Whether a repository's owner is one of the VM's GitHub owners (case aside, as GitHub). */
export function ownerAllowed(repository: string, owners: string[]): boolean {
  const owner = repository.split('/')[0]!.toLowerCase()
  return owners.some(o => o.toLowerCase() === owner)
}

/** One VM's connection help, `GET /vms/<vm>/ssh-config` (`agentbox ssh-config <vm> --json`):
 * the Host setup's mode, and the VM's block while it has SSH access (`hosts` is empty without). */
export interface SshConfig {
  mode: string
  hosts: {
    vm: string
    /** `<vm>.agentbox`: the block's Host and HostKeyAlias */
    host: string
    options: Record<string, string | number>
    /** the `~/.ssh/config` block, as `agentbox ssh-config` prints it */
    config: string
    /** the host key's `known_hosts` line under the alias; null before the Host made one */
    known_hosts: string | null
    /** the command that connects once the block and the line are in place */
    command: string
  }[]
}

/** A key of a copy from another VM, as `agentbox add-ssh-key <vm> --from <other> --json` names
 * it; fields agentbox could not read of a key it left out are missing. */
export interface SshCopiedKey {
  type?: string
  fingerprint?: string
  name?: string
}

/** The answer to a copy of another VM's SSH keys (`POST /vms/<vm>/ssh-keys` with `from`): the
 * keys that went in, and those left out with agentbox's code and English message. */
export interface SshCopy {
  vm: string
  from: string
  added: SshCopiedKey[]
  skipped: (SshCopiedKey & { error: string, message: string })[]
  enabled: boolean
  keys: number
}

/** Codes of a change of SSH access that agentbox saved but that has not reached the VM (yet). */
export const SSH_SAVED_CODES = ['ssh_missing', 'ssh_pending', 'ssh_not_applied']
/**
 * The longest key file the UI reads: a longer one is no key. It sits well inside the Control
 * Room's 8 KiB body limit (with the name and the JSON around the key) and holds any key agentbox
 * takes (RSA of 16384 bits is ~2.8 KiB).
 */
export const SSH_KEY_MAX_BYTES = 4096
/** At most so many SSH keys per VM (agentbox/sshkeys.py MAX_KEYS). */
export const SSH_MAX_KEYS = 16

/** A key's name as agentbox takes it: printable, at most 100 characters (agentbox/sshkeys.py). */
export function looksLikeSshKeyName(name: string): boolean {
  return name.length <= 100 && [...name].every(c => c >= ' ' && !(c >= '\u007f' && c <= '\u009f'))
}
