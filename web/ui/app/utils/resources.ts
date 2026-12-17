// The resources module (ADR 0026): every resource of the Control Room API the UI reads, declared
// once, in one cache (TanStack Query), and the table of what a live event does to it. A view asks
// for a resource by name (`useResource('images')`) and gets its data, whether it is loading and
// its failure; it knows neither the path nor when the data is read again.
//
// Changes are declared here too (CHANGES) and run through it (`useChange('rebuild')`): it runs the
// request, marks what the change makes stale and presents a failure where utils/failures.ts says.
//
// Data is read again only for a reason the stream or the owner gives: a row of the table below
// (an event), the resources an Activity entry names (`stale`: the Host's table, agentbox/stale.py),
// a change made in this browser, a `hello` with `resumed: false`
// that is not the first, or "Retry"; a resource the Host sends no event about (`fresh`) when a
// view of it opens; and a view that must decide on a read newer than what the owner just did
// (`readAfter`: a link followed on an open page, read as a stale mark would be). Never by the
// module's clock (a view may choose its own: `every`), never on window focus, never as an
// automatic retry; a read that failed because the Control Room could not be reached is read again
// with the next `hello`.
import { hashKey, keepPreviousData, notifyManager, QueryClient, useMutation, useQueries, useQuery } from '@tanstack/vue-query'
import { computed, type ComputedRef, getCurrentScope, type MaybeRefOrGetter, onScopeDispose, type Ref, ref, toValue } from 'vue'
import { api, ApiError } from './api'
import { type AlertGroup, allowlistEntryPath, type AllowlistEntry, type BlockedDestination, type DomainCheck, entryPath, forbidPath, type ForbidEntry,
  type GithubAppOverview, type GithubTokens, type HarmlessMark, type LegitimateDomain, type RegexCheck, regexCheckPath, type RegexList, type SshConfig,
  type Target, type Watchlist } from './access'
import { useChangeToast } from '../composables/useChangeToast'
import { failurePlace, type FailurePlace, unreachable } from './failures'
import { applyBuild, type BuildEvent, type BuildLog, type BuildLogEvent, buildLogPath, type ContainerfileText, type ImagesOverview, joinLog, withLogEvent } from './images'
import { firstSample, type HostOverview, type HostSample, noReadings, withSample } from './host'
import type { SettingInfo, SettingValue } from './settings'
import type { Pairings } from './vm'
import { type ActivityEntry, type ActivityParams, activityQuery, type ActivityResult, activityText, isEntry, matchesFilter, type Translator, withEntry } from './activity'
import { joinVmLog, type LogFilters, type VmLog, vmLogPath } from './vmRules'
import type { HostReboot, Live, ServicesEvent, SystemState, VersionInfo, Vm, VmList, WatchState } from './live'
import { vmList, withVm } from './vmRules'

// query-core hands results to the views through setTimeout(0) by default; a microtask gives them
// in the same turn, which the tests wait for with flushPromises. Production takes the same path.
notifyManager.setScheduler(queueMicrotask)

// ---- the resources ---------------------------------------------------------------------------

interface Declaration<T, P> {
  /** `held`: the copy in the cache, for a resource read on from where it is (a Build's log) */
  path: (params: P, held: T | undefined) => string
  /** an answer that continues the held copy, joined to it */
  merge?: (held: T | undefined, answer: any) => T
  /** what a copy becomes when events were missed (a reconnect that could not resume), before it
   * is read again: one read on from where it is must not take later events past the gap */
  missed?: (held: T) => T
  /** the copy read still has a gap (its answer was cut short, or events were skipped meanwhile):
   * read on right after it */
  readOn?: (data: T) => boolean
  /** the Host sends no event about its changes: read again whenever a view of it opens (the owner
   * on #216) */
  fresh: boolean
  /** not kept once no view shows it (a copy each view opening reads anew anyway) */
  forget: boolean
  /** pushed whole over the stream, on connect and whenever it changes: an event writes the copy
   * also when there is none yet, it is kept while no view shows it, and neither a view that opens
   * nor a reconnect that could not resume reads it (the stream sends it); its GET is the fallback,
   * for a row that marks it stale and for Retry */
  pushed: boolean
  /** an event writes a first copy also when there is none yet (the Host's sample), which is then
   * read for the rest (its history) */
  seeds: boolean
  /** at least this many ms between the end of a read of a copy and the next (the API asks it of
   * a VM's blocked list): a stale mark meanwhile waits */
  spacing: number
  /** codes the Host answers for a state, not a failure: read as this data */
  states: Record<string, () => T>
  /** of a resource with parameters: the copies an event or an Activity entry that names it makes
   * stale, those of its VM or Image (every copy when it gives none) */
  ofEntry?: (entry: Concerns) => Partial<P> | undefined
  /** only carry the types of the answer and of the parameters */
  answer?: T
  params?: P
}

/** A resource: its path, or for one with parameters (a VM's), its path from them. */
function declare<T, P = undefined>(path: string | ((params: P, held: T | undefined) => string),
  options: { fresh?: boolean, forget?: boolean, pushed?: boolean, seeds?: boolean, spacing?: number, states?: Record<string, () => T>,
    merge?: (held: T | undefined, answer: any) => T, missed?: (held: T) => T, readOn?: (data: T) => boolean,
    ofEntry?: (entry: Concerns) => Partial<P> | undefined } = {}): Declaration<T, P> {
  return { path: typeof path === 'string' ? () => path : path, fresh: !!options.fresh, forget: !!options.forget, pushed: !!options.pushed, seeds: !!options.seeds,
    spacing: options.spacing ?? 0, states: options.states ?? {}, merge: options.merge, missed: options.missed, readOn: options.readOn,
    ofEntry: options.ofEntry }
}

/** What an event or an Activity entry concerns: its VM, and its parameters (an Image's `name`). */
interface Concerns { vm?: string | null, params?: Record<string, unknown> | null }

/** The copies of the entry's VM (every VM's when it names none). */
const entryVm = (entry: Concerns) => (entry.vm ? { vm: entry.vm } : undefined)
/** The copies of the Image the entry's `name` names (every Image's when it names none). */
const entryImage = (entry: Concerns) => (typeof entry.params?.name === 'string' && entry.params.name ? { image: entry.params.name } : undefined)

const RESOURCES = {
  // the VMs and the problems of their records (`state` and `vm` events)
  vms: declare<VmList>('/vms', { pushed: true, merge: (_held, answer: Partial<VmList>) => vmList(answer) }),
  // the root helper `agentbox watch`, the Host-reboot notice, the services and their warnings
  // (`watch`, `host-reboot` and `services` events)
  // (`updating` comes with the `services` event only: a read keeps it)
  system: declare<SystemState>('/system', { pushed: true, merge: (held, answer: SystemState) => ({ ...answer, updating: held?.updating }) }),
  images: declare<ImagesOverview>('/images'),
  // a VM's Paired devices: the Activity entries of its VM that change them name them, those of
  // `agentbox watch` for a device that paired inside Orca or is gone among them
  pairings: declare<Pairings, { vm: string }>(p => `/vms/${p.vm}/pairings`, { ofEntry: entryVm }),
  // the tokens a VM got and the requests refused, for a period
  githubTokens: declare<GithubTokens, { vm: string, since: string }>(p => `/vms/${p.vm}/github-tokens?since=${encodeURIComponent(p.since)}`,
    { ofEntry: entryVm }),
  // a VM's SSH connection help (its `~/.ssh/config` block and host key)
  sshConfig: declare<SshConfig, { vm: string }>(p => `/vms/${p.vm}/ssh-config`, { ofEntry: entryVm }),
  // an App installed or uninstalled on GitHub: nothing on the Host records it; no App set up is a
  // state, not a failure
  githubApp: declare<GithubAppOverview>('/github-app', {
    fresh: true,
    states: { github_app_missing: () => ({ apps: [], missing: [], none: true }) },
  }),
  // the Host's readings with 30 minutes of history; a Host without a sampler is a state
  host: declare<HostOverview>('/host', { seeds: true, states: { readings_unavailable: noReadings } }),
  // the UI build installed (the `version` event) and the Release of Agent Box the Host runs
  version: declare<VersionInfo>('/version'),
  // a Build's log: read on after the held cursor, so only what is new comes
  buildLog: declare<BuildLog, { image: string, build: string }>((p, held) => buildLogPath(p.image, p.build, held),
    { merge: joinLog, missed: log => ({ ...log, gap: true }), readOn: log => !!log.gap }),
  // a VM's journal for the filters the owner applied (`shown`: each "Show", and each opening of
  // the tab, is a new copy, the newest entries read anew): read on after the held cursor while
  // following, by the view's clock (what one answer could not hold comes with the next), and
  // when marked stale (the journal's cursor does not depend on the stream); nothing on the Host
  // says when it grows
  vmLog: declare<VmLog, { vm: string, filters: LogFilters, shown: number }>((p, held) => vmLogPath(p.vm, p.filters, held),
    { fresh: true, forget: true, merge: joinVmLog }),
  // the Allowlist: every entry (`filter` `*`), those for all VMs (`all`), or those that apply to a
  // VM; a VM's entries (its Web tab) and its Forbids; an allow and a Forbid change both (ADR
  // 0024). Their counts (uses and refusals in the last 24 hours) change with no event: read
  // whenever a view of them opens
  allowlist: declare<AllowlistEntry[], { filter: string }>(p => `/allowlist${p.filter === '*' ? '' : `?vm=${encodeURIComponent(p.filter)}`}`, { fresh: true }),
  // every VM's, whatever an entry concerns: a VM's entries list those for all VMs, with the Forbids
  // of every VM they meet (`forbidden_for`)
  vmAllowlist: declare<AllowlistEntry[], { vm: string }>(p => `/vms/${p.vm}/allowlist`, { fresh: true }),
  forbids: declare<ForbidEntry[], { vm: string }>(p => `/vms/${p.vm}/forbids`, { fresh: true }),
  // what a VM was refused in the last 24 hours: most refusals come with no event (a Forbid's, a
  // connection with no name, a hold past those announced), so read whenever its view opens; at
  // most one read a second (the API asks it)
  blocked: declare<BlockedDestination[], { vm: string }>(p => `/vms/${p.vm}/blocked`, { fresh: true, spacing: 1000, ofEntry: entryVm }),
  // the hand-maintained Watchlist (with the state of the Feeds), the Legitimate domains and the
  // Harmless marks
  watchlist: declare<Watchlist>('/watchlist'),
  legitimate: declare<LegitimateDomain[]>('/watchlist/legitimate'),
  harmless: declare<HarmlessMark[]>('/watchlist/harmless'),
  // a VM's Alerts of the last 24 hours (harmless destinations left out): they age out with no
  // event, so read whenever a view of them opens; gathered for at most a second through a burst of
  // `alert` events
  alerts: declare<AlertGroup[], { vm: string }>(p => `/vms/${p.vm}/alerts`, { fresh: true, spacing: 1000, ofEntry: entryVm }),
  // what the Watchlist, the Feeds and the patterns say of a domain; it changes with them
  domainCheck: declare<DomainCheck, { domain: string }>(p => `/watchlist/check?domain=${encodeURIComponent(p.domain)}`),
  // a pattern's preview: what it matches of the destinations seen in the last 7 days, which change
  // with no event; read when asked, not kept once no view shows it
  regexCheck: declare<RegexCheck, { list: RegexList, pattern: string, host: string, scope?: string, asked: number }>(
    p => regexCheckPath(p.list, p.pattern, p.host, p.scope), { fresh: true, forget: true }),
  // the Settings (the form holds a draft of them; a VM's defaults and Open web's longest
  // duration read them too)
  settings: declare<{ settings: Record<string, SettingInfo> }>('/settings'),
  // the Activity timeline for a filter, the newest `lines` entries (`since`: only that recent)
  activity: declare<ActivityResult, ActivityParams>(p => `/activity?${activityQuery(p, p.lines, p.since)}`),
  // an Image's Containerfile: the installed Release's, or its Recipe's
  containerfile: declare<ContainerfileText, { image: string }>(p => `/images/${encodeURIComponent(p.image)}/containerfile`,
    { ofEntry: entryImage }),
}

export type ResourceName = keyof typeof RESOURCES
export type ResourceParams<N extends ResourceName> = (typeof RESOURCES)[N] extends Declaration<any, infer P> ? P : never
export type ResourceData<N extends ResourceName> = NonNullable<(typeof RESOURCES)[N]['answer']>

/** The key of a copy in the cache: `[name]`, or `[name, params]` for one with parameters. */
const keyOf = (name: ResourceName, params?: unknown) => (params === undefined ? [name] : [name, params])

// ---- what an event does ----------------------------------------------------------------------

/** A resource an event or an Activity entry makes stale: by its name, or for one with
 * parameters, only those of the event (its VM's, its Image's). */
type Stale = ResourceName | { name: ResourceName, params: (entry: Concerns) => unknown }

/** A resource an event or an Activity entry names: only the copies of what it concerns, where the
 * resource says which (`ofEntry`). */
function ofEntry(name: ResourceName): Stale {
  const of = (RESOURCES[name] as Declaration<unknown, unknown>).ofEntry
  return of ? { name, params: of } : name
}

/** The names of every resource (what an Activity entry's `stale` may name). */
export const RESOURCE_NAMES = Object.keys(RESOURCES) as ResourceName[]

/** One row: a live event either carries the whole object and is written into a resource
 * (`write` returns the new data, or null when it cannot place the event: the resource is stale
 * then), or only says that something changed (`stale` names the resources to read again). */
interface EventRow {
  /** for a `pushed` resource `data` is undefined while there is no copy; undefined back: none */
  write?: { [N in ResourceName]?: (data: ResourceData<N>, event: any) => ResourceData<N> | null | undefined }
  /** the parameters of the copy `write` goes into (a Build's log: the event's Image and Build);
   * none: the resource without parameters */
  writeParams?: (event: any) => unknown
  /** written into every copy of the resource, with its parameters (each Activity filter) */
  writeEach?: { [N in ResourceName]?: (data: ResourceData<N>, event: any, params: ResourceParams<N>, context: Context) => ResourceData<N> | null }
  /** `before`: the last event of this row, or with `key` the last of the same object */
  stale?: (event: any, before: any) => Stale[]
  /** compare per object (a VM by its name) */
  key?: (event: any) => string | undefined
  /** the objects known before their own first event: from each `state` event, which sends them
   * all (on connect too) */
  known?: (state: any) => any[]
}

/** A Build's log, of the event's Image and Build. */
const ofBuild = (event: { image?: string | null, build?: string | null }): Stale =>
  ({ name: 'buildLog', params: () => ({ image: event.image, build: event.build }) })

/** What a row may need of the page: the words an Activity entry shows in the UI's language. */
interface Context {
  words: (entry: ActivityEntry) => string
}

const ON_EVENT: Record<string, EventRow> = {
  // every VM and the problems of their records: the list (sorted by network, then name)
  state: {
    write: { vms: (_: VmList | undefined, list: Partial<VmList>) => vmList(list) },
  },
  // the version check, the update and the root helper: read alike by `system`
  watch: {
    write: { system: (data: SystemState | undefined, watch: WatchState) => ({ ...data, watch }) },
    // VM state may have changed unseen while the root helper was not running
    stale: (watch: WatchState, before: WatchState | undefined) => (before?.running === false && watch?.running === true ? ['vms'] : []),
  },
  'host-reboot': {
    write: { system: (data: SystemState | undefined, reboot: HostReboot) => ({ ...data, host_reboot: reboot }) },
  },
  // a UI build installed or removed; the Release comes with GET /version only
  version: {
    write: { version: (data: VersionInfo | undefined, event: VersionInfo) => (data ? { ...data, ...event } : undefined) },
  },
  // one whole Activity entry: into each timeline whose filter it passes (by agentbox's text or
  // the words the UI shows for it), newest first, no repeats (`addEntry`)
  activity: {
    writeEach: {
      activity: (data, entry, params, context) => (isEntry(entry) && matchesFilter(entry, params, context.words(entry))
        ? withEntry(data, entry, params.lines)
        : data),
    },
  },
  // one Build; once it ended, what it changed (the current Build, who uses what, older Builds
  // removed) is read again, and the end of its log
  build: {
    write: { images: (data, event: BuildEvent) => (event?.image && event.build ? applyBuild(data, event) : data) },
    stale: (event: BuildEvent) => (event?.status !== 'running'
      ? ['images', ...(event?.image && event.build ? [ofBuild(event)] : [])]
      : []),
  },
  // lines of a running Build's log: appended to it; lines skipped (`truncated`): the gap is read
  'build-log': {
    writeParams: (event: BuildLogEvent) => (event?.image && event.build ? { image: event.image, build: event.build } : undefined),
    write: { buildLog: (data, event: BuildLogEvent) => withLogEvent(data, event) },
    stale: (event: BuildLogEvent) => (event?.truncated && event.image && event.build ? [ofBuild(event)] : []),
  },
  // a VM's SSH access turned on or off, or its host key made: its connection help is read again
  // (whatever did it: the UI, the CLI, regenerate)
  vm: {
    // that VM, replaced in the list (or added to it)
    write: { vms: (data: VmList | undefined, vm: Vm) => (data && vm && typeof vm.name === 'string' ? withVm(data, vm) : data) },
    key: (vm: Vm) => vm?.name,
    known: (state: { vms?: Vm[] }) => (Array.isArray(state?.vms) ? state.vms : []),
    stale: (vm: Vm, before: Vm | undefined) => (before && vm?.name
      && (before.ssh?.enabled !== vm.ssh?.enabled || before.ssh?.host_key_fingerprint !== vm.ssh?.host_key_fingerprint)
      ? [{ name: 'sshConfig', params: () => ({ vm: vm.name }) }]
      : []),
  },
  // a sample of the Host's readings (every 5 s): the current one, appended to the history
  host: {
    write: { host: (data: HostOverview | undefined, sample: HostSample) => (data ? withSample(data, sample) : firstSample(sample)) },
  },
  // a VM was refused a destination (an Alert: its blocked list and its Alerts) or the proxy holds
  // one for it (its blocked list)
  alert: { stale: (event: { vm?: string | null }) => [ofEntry('blocked'), ofEntry('alerts')].filter(() => !!event?.vm) },
  held: { stale: (event: { vm?: string | null }) => [ofEntry('blocked')].filter(() => !!event?.vm) },
  // a VM got a GitHub token or was refused one: its list of tokens and requests is read again
  'github-token': {
    stale: () => [ofEntry('githubTokens')],
  },
  // the update of every Image ended: it may have built nothing, so no `build` event says so; the
  // version check ended (`available`, what a Build would update): started by hand, it records no
  // Activity entry
  services: {
    write: { system: (data: SystemState | undefined, event: ServicesEvent) => ({
      ...data,
      services: Array.isArray(event?.units) ? event.units : null,
      warnings: Array.isArray(event?.warnings) ? event.warnings : null,
      updating: typeof event?.updating === 'boolean' ? event.updating : undefined,
    }) },
    stale: (event, before) => ((before?.updating === true && event?.updating === false)
      || (versionCheckRuns(before) && !versionCheckRuns(event)) ? ['images'] : []),
  },
}

const VERSION_CHECK = 'agentbox-versions.service'

function versionCheckRuns(services: { units?: { unit?: string, state?: string }[] } | null | undefined) {
  const unit = services?.units?.find(u => u?.unit === VERSION_CHECK)
  return unit?.state === 'running' || unit?.state === 'stopping'
}

// ---- the changes -----------------------------------------------------------------------------

type Method = 'POST' | 'PUT' | 'PATCH' | 'DELETE'

export interface ChangeRequest {
  method: Method
  path: string
  body?: unknown
}

interface ChangeDeclaration<A> {
  request: (args: A) => ChangeRequest
  /** the resources it makes stale without an Activity entry saying so */
  stale: ResourceName[]
}

function declareChange<A = void>(request: (args: A) => ChangeRequest, stale: ResourceName[] = []): ChangeDeclaration<A> {
  return { request, stale }
}

/** Every change the views make, declared once: its request, and what it makes stale. A change
 * that records an Activity entry is read again through what that entry names (`stale`), once, so
 * it names nothing here (the owner on #215); a pushed resource (`vms`), which no entry's row
 * names, it does name. */
const CHANGES = {
  // the Images: a Build's `build` events and the Activity entries say what changed
  rebuild: declareChange((image: string) => ({ method: 'POST', path: '/builds', body: { image } })),
  updateImage: declareChange((a: { image: string, reset: string[] }) =>
    ({ method: 'POST', path: '/builds', body: a.reset.length ? { image: a.image, reset: a.reset } : { image: a.image } })),
  updateNow: declareChange((reset: string[]) => ({ method: 'POST', path: '/updates', body: reset.length ? { reset } : {} })),
  // the Settings (Activity kind `settings`)
  setSettings: declareChange((body: Record<string, SettingValue>) => ({ method: 'PATCH', path: '/settings', body })),
  // the GitHub Apps
  setGithubApp: declareChange((body: { app_id: number, private_key: string }) => ({ method: 'PUT', path: '/github-app', body })),
  removeGithubApp: declareChange((id: number) => ({ method: 'DELETE', path: `/github-app/${id}` })),
  // a VM's lifecycle: its new state comes as a `vm` event
  startVm: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/start` })),
  pauseVm: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/pause` })),
  restartVm: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/restart` })),
  resetVm: declareChange((a: { vm: string, start: boolean }) => ({ method: 'POST', path: `/vms/${a.vm}/reset`, body: { start: a.start } })),
  focus: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/focus` })),
  focusOff: declareChange(() => ({ method: 'DELETE', path: '/focus' })),
  // a VM's record
  createVm: declareChange((body: {
    name: string, image: string | null, memory_mib: number | null, data_disk_gib: number | null, github_owners: string[],
    copy_allowlist_from: string | null, copy_ssh_keys_from: string | null,
  }) => ({ method: 'POST', path: '/vms', body }), ['vms']),
  deleteVm: declareChange((a: { vm: string, deleteDataDisk: boolean }) =>
    ({ method: 'DELETE', path: `/vms/${a.vm}`, body: { confirm: a.vm, delete_data_disk: a.deleteDataDisk } })),
  setImage: declareChange((a: { vm: string, image: string, build: string | null }) =>
    ({ method: 'PUT', path: `/vms/${a.vm}/image`, body: { image: a.image, build: a.build } })),
  setMemory: declareChange((a: { vm: string, mib: number }) => ({ method: 'PUT', path: `/vms/${a.vm}/memory`, body: { memory_mib: a.mib } })),
  setEnv: declareChange((a: { vm: string, env: Record<string, string> }) => ({ method: 'PUT', path: `/vms/${a.vm}/env`, body: { env: a.env } })),
  setSecret: declareChange((a: { vm: string, name: string, value: string }) =>
    ({ method: 'PUT', path: `/vms/${a.vm}/secrets/${a.name}`, body: { value: a.value } })),
  removeSecret: declareChange((a: { vm: string, name: string }) => ({ method: 'DELETE', path: `/vms/${a.vm}/secrets/${a.name}` })),
  setContainerImageCleanup: declareChange((a: { vm: string, enabled?: boolean, days?: number }) =>
    ({ method: 'PUT', path: `/vms/${a.vm}/container-image-cleanup`, body: { enabled: a.enabled, days: a.days } })),
  // the VM's own hold time, in place of the Setting hold_seconds; its proxy takes it without a restart
  setHoldTime: declareChange((a: { vm: string, seconds: number }) => ({ method: 'PUT', path: `/vms/${a.vm}/hold-time`, body: { seconds: a.seconds } })),
  removeHoldTime: declareChange((vm: string) => ({ method: 'DELETE', path: `/vms/${vm}/hold-time` })),
  // a VM's access: GitHub owners, its Claude token (it stays on the Host), SSH access and keys
  // these change the VM's record, which no `vm` event may report at once (owners, the token's
  // presence, SSH access and keys): the VM list is read again, also after a failure that saved
  setOwners: declareChange((a: { vm: string, owners: string[] }) => ({ method: 'PUT', path: `/vms/${a.vm}/github-owners`, body: { owners: a.owners } }), ['vms']),
  setClaudeToken: declareChange((a: { vm: string, token: string }) => ({ method: 'PUT', path: `/vms/${a.vm}/claude-token`, body: { token: a.token } }), ['vms']),
  removeClaudeToken: declareChange((vm: string) => ({ method: 'DELETE', path: `/vms/${vm}/claude-token` }), ['vms']),
  setSsh: declareChange((a: { vm: string, enabled: boolean }) => ({ method: 'PUT', path: `/vms/${a.vm}/ssh`, body: { enabled: a.enabled } }), ['vms']),
  addSshKey: declareChange((a: { vm: string, key: string, name: string }) =>
    ({ method: 'POST', path: `/vms/${a.vm}/ssh-keys`, body: { key: a.key, ...(a.name ? { name: a.name } : {}) } }), ['vms']),
  copySshKeys: declareChange((a: { vm: string, from: string }) => ({ method: 'POST', path: `/vms/${a.vm}/ssh-keys`, body: { from: a.from } }), ['vms']),
  removeSshKey: declareChange((a: { vm: string, fingerprint: string }) =>
    ({ method: 'POST', path: `/vms/${a.vm}/ssh-keys/remove`, body: { fingerprint: a.fingerprint } }), ['vms']),
  // pairing a device with a VM's Orca
  revealPairingCode: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/pairing-code`, body: { confirm: true } })),
  revokePairings: declareChange((vm: string) => ({ method: 'POST', path: `/vms/${vm}/pairings/revoke`, body: { confirm: vm } })),
  removePairing: declareChange((a: { vm: string, device: string }) => ({ method: 'POST', path: `/vms/${a.vm}/pairings/remove`, body: { device: a.device } })),
  // Allowlist entries and Forbids (Activity kind `allowlist`; an allow and a Forbid change both lists)
  allow: declareChange((a: { scope: string, domain?: string, regex?: string, duration: string, note: string }) => ({
    method: 'POST',
    path: '/allowlist',
    // a pattern is sent with its confirmation (its preview was shown and confirmed)
    body: { scope: a.scope, ...(a.regex ? { regex: a.regex, confirm: true } : { domain: a.domain }), duration: a.duration, ...(a.note ? { note: a.note } : {}) },
  })),
  extendEntry: declareChange((a: { entry: AllowlistEntry, duration: string }) =>
    ({ method: 'POST', path: allowlistEntryPath(a.entry, 'extend'), body: { duration: a.duration } })),
  makeEntryPermanent: declareChange((entry: AllowlistEntry) => ({ method: 'POST', path: allowlistEntryPath(entry, 'make-permanent') })),
  setEntryNote: declareChange((a: { entry: AllowlistEntry, note: string }) =>
    ({ method: 'PUT', path: allowlistEntryPath(a.entry, 'note'), body: { note: a.note } })),
  removeEntry: declareChange((entry: AllowlistEntry) => ({ method: 'DELETE', path: allowlistEntryPath(entry) })),
  forbid: declareChange((a: { vm: string, domain: string, duration: string, note: string }) => ({
    method: 'POST',
    path: `/vms/${encodeURIComponent(a.vm)}/forbids`,
    body: { domain: a.domain, duration: a.duration, ...(a.note ? { note: a.note } : {}) },
  })),
  extendForbid: declareChange((a: { forbid: ForbidEntry, duration: string }) =>
    ({ method: 'POST', path: forbidPath(a.forbid, 'extend'), body: { duration: a.duration } })),
  makeForbidPermanent: declareChange((forbid: ForbidEntry) => ({ method: 'POST', path: forbidPath(forbid, 'make-permanent') })),
  setForbidNote: declareChange((a: { forbid: ForbidEntry, note: string }) =>
    ({ method: 'PUT', path: forbidPath(a.forbid, 'note'), body: { note: a.note } })),
  removeForbid: declareChange((forbid: ForbidEntry) => ({ method: 'DELETE', path: forbidPath(forbid) })),
  // Open web: its time comes with the VM (`open_web_until`)
  openWeb: declareChange((a: { vm: string, minutes: number }) => ({ method: 'POST', path: `/vms/${a.vm}/open-web`, body: { minutes: a.minutes } })),
  closeWeb: declareChange((vm: string) => ({ method: 'DELETE', path: `/vms/${vm}/open-web` })),
  // the Workflow grant (ADR 0027): it comes with the VM (`workflow_grant`)
  allowWorkflows: declareChange((a: { vm: string, repository: string, minutes: number }) =>
    ({ method: 'PUT', path: `/vms/${a.vm}/workflow-grant`, body: { repository: a.repository, minutes: a.minutes } })),
  endWorkflows: declareChange((vm: string) => ({ method: 'DELETE', path: `/vms/${vm}/workflow-grant` })),
  // the Watchlist kept by hand, Legitimate domains, Harmless marks, Alerts seen (each records an
  // Activity entry: watch-*, legitimate-*, mark-harmless, unmark-harmless, mark-seen)
  watchAdd: declareChange((a: { target: Target, category: string, source: string, note: string }) => ({
    method: 'POST',
    path: '/watchlist/entries',
    body: { ...targetBody(a.target), category: a.category, ...(a.source ? { source: a.source } : {}), ...(a.note ? { note: a.note } : {}) },
  })),
  setWatchNote: declareChange((a: { target: Target, note: string }) =>
    ({ method: 'PUT', path: entryPath('/watchlist/entries', a.target, 'note'), body: { note: a.note } })),
  watchRemove: declareChange((target: Target) => ({ method: 'DELETE', path: entryPath('/watchlist/entries', target) })),
  legitimateAdd: declareChange((a: { target: Target, note: string }) => ({
    method: 'POST',
    path: '/watchlist/legitimate',
    body: { ...targetBody(a.target), ...(a.note ? { note: a.note } : {}) },
  })),
  setLegitimateNote: declareChange((a: { target: Target, note: string }) =>
    ({ method: 'PUT', path: entryPath('/watchlist/legitimate', a.target, 'note'), body: { note: a.note } })),
  legitimateRemove: declareChange((target: Target) => ({ method: 'DELETE', path: entryPath('/watchlist/legitimate', target) })),
  markHarmless: declareChange((target: Target) => ({ method: 'PUT', path: entryPath('/watchlist/harmless', target) })),
  unmarkHarmless: declareChange((target: Target) => ({ method: 'DELETE', path: entryPath('/watchlist/harmless', target) })),
  markSeen: declareChange((a: { vm: string, domain?: string }) =>
    ({ method: 'POST', path: `/vms/${a.vm}/alerts/seen`, body: a.domain ? { domain: a.domain } : {} })),
}

/** A domain or a pattern in a request's body. */
function targetBody(t: Target) {
  return t.regex != null ? { regex: t.regex } : { domain: t.domain }
}

export type ChangeName = keyof typeof CHANGES
export type ChangeArgs<N extends ChangeName> = Parameters<(typeof CHANGES)[N]['request']>[0]

// ---- the cache -------------------------------------------------------------------------------

/** The cache and its wiring to one live connection. */
export function createResources(live: Pick<Live, 'on' | 'state'>, context: Context = { words: () => '' }) {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: Infinity,
        retry: false,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        refetchInterval: false,
        networkMode: 'always',
      },
    },
  })

  // what the stream pushed stays while no view shows it: the next view shows it at once
  // (and is read by the module only: its read is the default of the copy)
  for (const [name, declaration] of Object.entries(RESOURCES) as [ResourceName, Declaration<unknown, unknown>][]) {
    if (declaration.pushed) client.setQueryDefaults([name], { gcTime: Infinity, queryFn: ({ queryKey }: { queryKey: readonly unknown[] }) => read(name, queryKey[1] as never) })
  }

  // replays: events that arrived while a read of their copy was on the way (by the hash of its
  // key), applied to its answer, so that the older answer does not undo them
  const replays = new Map<string, Set<((data: any) => any)[]>>()
  // copies (by the hash of their key) to read once more when the read on the way ends: it may
  // have started before what made them stale
  const again = new Set<string>()

  async function read<N extends ResourceName>(name: N, params?: ResourceParams<N>): Promise<ResourceData<N>> {
    const queryKey = keyOf(name, params)
    const pending: ((data: any) => any)[] = []
    const set = replays.get(hashKey(queryKey)) ?? new Set()
    replays.set(hashKey(queryKey), set)
    set.add(pending)
    try {
      const declaration = RESOURCES[name] as Declaration<ResourceData<N>, unknown>
      const held = client.getQueryData<ResourceData<N>>(queryKey)
      let data: ResourceData<N>
      try {
        const answer = await api<ResourceData<N>>(declaration.path(params, held))
        data = declaration.merge ? declaration.merge(held, answer) : answer
      }
      catch (e) {
        const state = e instanceof ApiError && Object.hasOwn(declaration.states, e.code) ? declaration.states[e.code] : undefined
        if (!state) throw e
        data = state()
      }
      for (const apply of pending) {
        const next = apply(data)
        if (next === null) again.add(hashKey(queryKey))
        else if (next !== undefined) data = next
      }
      if (declaration.readOn?.(data)) again.add(hashKey(queryKey))
      return data
    }
    finally {
      set.delete(pending)
      if (!set.size) replays.delete(hashKey(queryKey))
    }
  }

  // copies of a resource with `spacing` whose stale mark waits for its time, or for the end of
  // the read on the way
  const waiting = new Map<string, ReturnType<typeof setTimeout>>()
  const afterRead = new Set<string>()

  /** Mark a resource stale, with every set of its parameters or only these: a view that shows a
   * copy reads it again, at once or, when a read of that copy is on the way, right after it; one
   * that is not shown reads it when it is next shown. */
  function markStale(name: ResourceName, params?: unknown): Promise<void> {
    const queryKey = keyOf(name, params)
    const spacing = (RESOURCES[name] as Declaration<unknown, unknown>).spacing
    if (!spacing) return markStaleNow(queryKey)
    // each copy at its own time: a spacing after its last read ended (one on the way: after it)
    const marks: Promise<void>[] = []
    for (const query of client.getQueryCache().findAll({ queryKey })) {
      if (waiting.has(query.queryHash)) continue
      if (query.state.fetchStatus === 'fetching') {
        afterRead.add(query.queryHash)
        continue
      }
      const wait = Math.max(query.state.dataUpdatedAt, query.state.errorUpdatedAt) + spacing - Date.now()
      if (wait <= 0) {
        marks.push(markStaleNow(query.queryKey))
        continue
      }
      waiting.set(query.queryHash, setTimeout(() => {
        waiting.delete(query.queryHash)
        void markStale(name, query.queryKey[1])
      }, wait))
    }
    return Promise.all(marks).then(() => {})
  }

  /** A read of one copy that starts after this call: the copy is marked stale (markStale, so it
   * is read when its rules allow, after its spacing too). A read on the way does not count; one
   * an earlier stale mark waits for counts once it starts. `done` resolves once such a read ended,
   * however it ended; `cancel` stops waiting for it. */
  function readAfter(name: ResourceName, params?: unknown): { done: Promise<void>, cancel: () => void } {
    const hash = hashKey(keyOf(name, params))
    let started = false
    let stop = () => {}
    const done = new Promise<void>((resolve) => {
      stop = client.getQueryCache().subscribe((event) => {
        if (event.type !== 'updated' || event.query.queryHash !== hash) return
        if (event.action.type === 'fetch') started = true
        else if (started && (event.action.type === 'success' || event.action.type === 'error')) {
          stop()
          resolve()
        }
      })
    })
    void markStale(name, params)
    return { done, cancel: () => stop() }
  }

  function markStaleNow(queryKey: readonly unknown[]): Promise<void> {
    for (const query of client.getQueryCache().findAll({ queryKey, fetchStatus: 'fetching' })) again.add(query.queryHash)
    // a pushed resource no view reads by itself: read its copy now
    // (a change does not wait for it: the stream may tell it sooner)
    if ((RESOURCES[queryKey[0] as ResourceName] as Declaration<unknown, unknown>).pushed) {
      for (const query of client.getQueryCache().findAll({ queryKey })) {
        if (query.state.fetchStatus !== 'fetching') void client.fetchQuery({ queryKey: query.queryKey, staleTime: 0 }).catch(() => {})
      }
      return Promise.resolve()
    }
    return client.invalidateQueries({ queryKey, predicate: query => query.state.fetchStatus !== 'fetching' }, { cancelRefetch: false })
  }

  function markStaleBy(stale: Stale, event: Concerns) {
    if (typeof stale === 'string') void markStale(stale)
    else void markStale(stale.name, stale.params(event ?? {}))
  }

  function write<N extends ResourceName>(name: N, params: unknown, apply: (data: ResourceData<N>) => ResourceData<N> | null) {
    const queryKey = keyOf(name, params)
    const pendings = replays.get(hashKey(queryKey))
    if (pendings?.size) for (const p of pendings) p.push(apply)
    const query = client.getQueryCache().find<ResourceData<N>>({ queryKey, exact: true })
    const data = query?.state.data
    if (data === undefined) {
      // a pushed resource, or one an event seeds: the event is its first copy
      const declaration = RESOURCES[name] as Declaration<unknown, unknown>
      if (!declaration.pushed && !declaration.seeds) return
      const first = apply(undefined as never)
      if (first === undefined || first === null) return
      const failed = query?.state.status === 'error' ? query.state.error : null
      client.setQueryData(queryKey, first)
      // read for the rest, unless a read is on the way already (it takes this event too) or the
      // last one failed (no automatic retry: Retry reads it, with its failure still shown)
      if (failed) query!.setState({ status: 'error', error: failed, isInvalidated: true })
      else if (declaration.seeds && query?.state.fetchStatus !== 'fetching') void markStale(name, params)
      return
    }
    const next = apply(data)
    if (next === null) void markStale(name, params)
    // only the data: a stale mark and a failed read's error stay (setQueryData would clear both)
    else if (next !== undefined && next !== data) query!.setState({ data: next, dataUpdatedAt: Date.now() })
  }

  const offs = [client.getQueryCache().subscribe((event) => {
    if (event.type !== 'updated' || (event.action.type !== 'success' && event.action.type !== 'error')) return
    if (again.delete(event.query.queryHash)) void markStaleNow(event.query.queryKey)
    // a read that ended took what a waiting mark was for (it was set while no read was on the way)
    const timer = waiting.get(event.query.queryHash)
    if (timer) {
      clearTimeout(timer)
      waiting.delete(event.query.queryHash)
    }
    if (afterRead.delete(event.query.queryHash)) void markStale(event.query.queryKey[0] as ResourceName, event.query.queryKey[1])
  })]

  // the last of each event, for a row that compares (`services`: did the update end?), per object
  // for a row with a key (`vm`: a VM's SSH access)
  const before = new Map<string, unknown>()
  const slot = (eventName: string, row: EventRow, data: unknown) => (row.key ? `${eventName}:${row.key(data)}` : eventName)
  /** The objects a row compares, from a `state` event, which sends them all: an object it already
   * knew is compared as its own event would be. */
  function know(state: unknown) {
    for (const [eventName, row] of Object.entries(ON_EVENT)) {
      for (const item of row.known?.(state) ?? []) {
        const key = slot(eventName, row, item)
        for (const stale of row.stale?.(item, before.get(key)) ?? []) markStaleBy(stale, item)
        before.set(key, item)
      }
    }
  }
  offs.push(live.on('state', (state: unknown) => know(state)))
  offs.push(...Object.entries(ON_EVENT).map(([eventName, row]) => live.on(eventName, (data: unknown) => {
    for (const [name, apply] of Object.entries(row.write ?? {}) as [ResourceName, (d: any, e: any) => any][]) {
      write(name, row.writeParams?.(data), d => apply(d, data))
    }
    for (const [name, apply] of Object.entries(row.writeEach ?? {}) as [ResourceName, (d: any, e: any, p: any, c: Context) => any][]) {
      for (const query of client.getQueryCache().findAll({ queryKey: [name] })) {
        const params = query.queryKey[1]
        write(name, params, d => apply(d, data, params, context))
      }
    }
    for (const stale of row.stale?.(data, before.get(slot(eventName, row, data))) ?? []) markStaleBy(stale, data as Concerns)
    before.set(slot(eventName, row, data), data)
  })))

  // the resources the entry names (the Host's table, agentbox/stale.py), of its VM or Image
  offs.push(live.on('activity', (entry: (Concerns & { stale?: unknown }) | null) => {
    for (const name of entry && Array.isArray(entry.stale) ? entry.stale : []) {
      if (typeof name === 'string' && Object.hasOwn(RESOURCES, name)) markStaleBy(ofEntry(name as ResourceName), entry!)
    }
  }))

  // a stream id: a `hello` came before the cache was made
  let helloSeen = live.state.stream !== null
  offs.push(live.on('hello', (data: { resumed?: boolean } | null) => {
    // a reconnect that could not resume missed events: everything is stale (the first `hello`
    // of the page is no reconnect)
    const missed = helloSeen && data?.resumed === false
    helloSeen = true
    for (const query of client.getQueryCache().getAll()) {
      const [name, params] = query.queryKey as [ResourceName, unknown?]
      const gap = missed ? (RESOURCES[name] as Declaration<unknown, unknown>).missed : undefined
      if (gap) {
        // the copy, and the answer of a read on the way, have a gap
        for (const pending of replays.get(query.queryHash) ?? []) pending.push(gap)
        if (query.state.data !== undefined) query.setState({ data: gap(query.state.data) })
      }
      // the connection is there: a read that failed because the Control Room could not be
      // reached is read again
      // (a pushed one comes with the stream again)
      const pushed = (RESOURCES[name] as Declaration<unknown, unknown>).pushed
      if ((missed && !pushed) || (query.state.status === 'error' && unreachable(query.state.error))) {
        void markStale(name, params)
      }
    }
  }))

  return {
    client,
    read,
    markStale,
    readAfter,
    stop() {
      for (const off of offs) off()
      for (const timer of waiting.values()) clearTimeout(timer)
      client.clear()
    },
  }
}

export type Resources = ReturnType<typeof createResources>
let resources: Resources | null = null

function useResources(): Resources {
  resources ??= createResources(useLive(), { words: activityWords() })
  return resources
}

/** The words of an Activity entry in the UI's language, as it shows them (useActivityText): from
 * the app's i18n, whose language may change. */
function activityWords(): Context['words'] {
  const i18n = useNuxtApp().$i18n
  const tr: Translator = {
    t: (key, values) => i18n.t(key, values ?? {}), te: key => i18n.te(key),
    get locale() { return i18n.locale.value },
  }
  return entry => activityText(entry, tr)
}

/** The cache and its wiring, made now (before the live stream opens: it keeps what is pushed). */
export function startResources() {
  useResources()
}

/** Tests only: the cache and its wiring. */
export function resourcesForTests(): Resources {
  return useResources()
}

/** Forget every resource (signing out). */
export function clearResources() {
  resources?.stop()
  resources = null
}

// ---- what a view uses ------------------------------------------------------------------------

export interface ResourceOptions<P = undefined> {
  /** a read whose failure the view does not show (ReadFailure shows nothing) */
  extra?: boolean
  /** read only while this is true (a dialog: while it is open) */
  enabled?: MaybeRefOrGetter<boolean>
  /** the parameters of a resource that has them (a VM's: `{ vm }`); a change reads the new ones */
  params?: MaybeRefOrGetter<P>
  /** while the copy of new parameters is read, show the one before (a period or filter changed) */
  keepPrevious?: boolean
  /** read again by the clock, every this many ms (false: not): the view's own choice, never the
   * module's (the Log tab while it follows) */
  every?: MaybeRefOrGetter<number | false>
}

export interface Resource<T> {
  name: ResourceName
  /** the parameters of the copy shown (its failure names them: "the Alerts of work") */
  params?: unknown
  /** the last answer; undefined until one came */
  data: Readonly<Ref<T | undefined>>
  /** nothing came yet and a read is on the way */
  loading: ComputedRef<boolean>
  /** a read is on the way (the first or a read again) */
  fetching: ComputedRef<boolean>
  /** with `keepPrevious`: the data shown is the copy of the parameters before, the new one is read */
  previous: ComputedRef<boolean>
  /** why the last read failed; null after one that succeeded */
  error: Readonly<Ref<unknown>>
  extra: boolean
  /** read it again now ("Retry") */
  retry: () => Promise<void>
  /** read it again when the module's rules allow (a stale mark: after its spacing, after a read on
   * the way): resolves once a read that started after the call ended, however it ended */
  readAfter: () => Promise<void>
}

/** readAfter() of a view: what it still waits for ends with the view. */
function readAfterOf(r: Resources, name: ResourceName): (params: unknown) => Promise<void> {
  const cancels = new Set<() => void>()
  if (getCurrentScope()) onScopeDispose(() => { for (const cancel of cancels) cancel() })
  return (params) => {
    const { done, cancel } = r.readAfter(name, params)
    cancels.add(cancel)
    return done.finally(() => cancels.delete(cancel))
  }
}

/** The options of a resource: with its parameters when it has them. */
type OptionsOf<N extends ResourceName> = ResourceParams<N> extends undefined
  ? [options?: ResourceOptions]
  : [options: ResourceOptions<ResourceParams<N>> & { params: MaybeRefOrGetter<ResourceParams<N>> }]

/** A resource by name, for a view: one shared copy per resource (and set of parameters), kept
 * current by the tables above. */
export function useResource<N extends ResourceName>(name: N, ...[options = {}]: OptionsOf<N>): Resource<ResourceData<N>> {
  const r = useResources()
  const params = () => toValue(options.params)
  const after = readAfterOf(r, name)
  const query = useQuery({
    // one copy per resource, and per set of parameters for one that has them
    queryKey: computed(() => keyOf(name, params())),
    // the parameters of the copy read, from its own key
    queryFn: ({ queryKey }) => r.read(name, queryKey[1] as ResourceParams<N>),
    // one the Host sends no event about is read again whenever a view of it opens
    refetchOnMount: RESOURCES[name].fresh ? 'always' : true,
    ...(RESOURCES[name].forget ? { gcTime: 0 } : {}),
    placeholderData: options.keepPrevious ? keepPreviousData : undefined,
    // a computed, not a function: vue-query takes its change at once (stops the clock); it goes
    // on while the browser tab is in the background
    refetchInterval: computed(() => toValue(options.every) ?? false),
    refetchIntervalInBackground: true,
    // a pushed one is read by no view (the stream sends it); Retry still reads it
    enabled: () => toValue(options.enabled ?? true) && !RESOURCES[name].pushed,
  }, r.client)
  return {
    name,
    get params() { return params() },
    data: query.data as Readonly<Ref<ResourceData<N> | undefined>>,
    loading: computed(() => query.isLoading.value),
    fetching: computed(() => query.isFetching.value),
    previous: computed(() => query.isPlaceholderData.value),
    error: query.error,
    extra: !!options.extra,
    retry: async () => { await query.refetch() },
    readAfter: () => after(params()),
  }
}

/** One copy of a resource per set of parameters, for a view that shows several together (the
 * Alerts of every VM): each with its data, its failure and its Retry, kept current alike. */
export function useResourceEach<N extends ResourceName>(name: N,
  options: { params: MaybeRefOrGetter<ResourceParams<N>[]> }): ComputedRef<Resource<ResourceData<N>>[]> {
  const r = useResources()
  const list = () => toValue(options.params)
  const declaration = RESOURCES[name] as Declaration<unknown, unknown>
  const after = readAfterOf(r, name)
  const results = useQueries({
    queries: computed(() => list().map(params => ({
      queryKey: keyOf(name, params),
      queryFn: ({ queryKey }: { queryKey: readonly unknown[] }) => r.read(name, queryKey[1] as ResourceParams<N>),
      refetchOnMount: declaration.fresh ? 'always' as const : true,
      ...(declaration.forget ? { gcTime: 0 } : {}),
    }))),
  }, r.client)
  return computed(() => {
    const all = list()
    return results.value.map((result, i) => ({
      name,
      params: all[i],
      data: computed(() => result.data as ResourceData<N> | undefined),
      loading: computed(() => result.isLoading),
      fetching: computed(() => result.isFetching),
      previous: computed(() => false),
      error: computed(() => result.error),
      extra: false,
      retry: async () => { await result.refetch() },
      readAfter: () => after(all[i]),
    }))
  })
}

// ---- changes ---------------------------------------------------------------------------------

export interface ChangeOptions {
  /** sent from a form or a dialog: a failure appears there (ChangeFailure), else as a toast */
  form?: boolean
  /** the codes the view words itself: the module presents none of them */
  own?: string[]
  /** the toast's title for a failure (default: "That did not work") */
  failed?: () => string
}

export type ChangeResult<T> = { ok: true, data: T } | { ok: false, error: unknown }

export interface Change<A, T> {
  /** run the request; a failure is presented by its kind (utils/failures.ts). While a run is on
   * the way another does nothing (`{ ok: false, error: null }`) */
  run: (args: A) => Promise<ChangeResult<T>>
  busy: ComputedRef<boolean>
  /** the last failure; null after a success or reset() */
  error: Readonly<Ref<unknown>>
  /** the failure the form shows (ChangeFailure): none for an own code or one shown elsewhere */
  shown: ComputedRef<unknown>
  /** `shown` in the UI's words, for a view that puts it at one field (`field` of the failure) */
  text: ComputedRef<string | null>
  reset: () => void
}

/** A change by name, for a view, with the arguments its declaration takes. It runs through the
 * module (a TanStack Query mutation), marks what its declaration names stale, and presents its
 * failure where utils/failures.ts says, decided when it fails. */
export function useChange<N extends ChangeName, T = unknown>(name: N, options: ChangeOptions = {}): Change<ChangeArgs<N>, T> {
  const r = useResources()
  const live = useLive()
  const showToast = useChangeToast()
  const errorText = useErrorText()
  const declaration = CHANGES[name] as ChangeDeclaration<ChangeArgs<N>>
  const own = new Set(options.own ?? [])
  // the last failure and where it appears, decided when it failed (not again as the connection
  // changes); kept here, so a reset() while a request is on the way does not lose its answer
  const failure = ref<unknown>(null)
  const place = ref<FailurePlace | null>(null)
  const mutation = useMutation({
    mutationFn: (req: ChangeRequest) => api<T>(req.path, { method: req.method, body: req.body }),
    onSettled: async () => {
      await Promise.all(declaration.stale.map(stale => r.markStale(stale)))
    },
    // the request (a secret's value, a key) is not kept once the change is done
    gcTime: 0,
  }, r.client)
  function reset() {
    failure.value = null
    place.value = null
  }
  return {
    async run(args: ChangeArgs<N>) {
      // one at a time: a second run while the first is on the way does nothing
      if (mutation.isPending.value) return { ok: false, error: null }
      reset()
      try {
        return { ok: true, data: await mutation.mutateAsync(declaration.request(args)) }
      }
      catch (error) {
        failure.value = error
        place.value = error instanceof ApiError && own.has(error.code)
          ? null
          : failurePlace(error, { form: !!options.form, dropped: live.state.connection === 'reconnecting' })
        if (place.value === 'toast') showToast(error, options.failed?.())
        return { ok: false, error }
      }
      finally {
        mutation.reset()
      }
    },
    busy: computed(() => mutation.isPending.value),
    error: computed(() => failure.value),
    shown: computed(() => (place.value === 'form' ? failure.value : null)),
    text: computed(() => (place.value === 'form' ? errorText(failure.value) : null)),
    reset,
  }
}

