# Control Room UI

The browser side of the Control Room: a Nuxt app with Nuxt UI, client-side only, generated to
static files in `dist/` and served by the backend `web/agentbox-web`. npm runs **in a VM or
in CI only**, never on the Host ([ADR 0003](../../docs/adr/0003-no-node-on-the-host.md));
the Host installs the generated files without Node. `dist/` is **not committed**: CI builds
it from the lockfile ([ADR 0011](../../docs/adr/0011-the-control-room-ui-is-built-in-ci.md)).
The API it uses: [docs/control-room-api.md](../../docs/control-room-api.md).

## Working on it (in a VM)

```sh
cd web/ui
npm ci                   # exactly the lockfile; install scripts do not run (ignore-scripts),
                         # and none are needed
npm run prepare:nuxt     # what Nuxt's postinstall would do: types and .nuxt/
npm test                 # Vitest: components and units on happy-dom
npm run dev              # dev server with hot reload; /api/v1 is not proxied to a backend
npm run generate         # writes dist/ and checks it (scripts/check-dist.mjs)
```

Commit only the source (and `package-lock.json` when dependencies change); `dist/` is in
`.gitignore`. The same source always gives the same `dist/` (fixed `buildId`, no build time
in the page), so an unchanged UI keeps its version.

To check a build with the real backend, run `python3 -m unittest tests.test_control_room_ui`
from the repo root after `npm run generate`: it serves `dist/` against the fake agentbox and
checks the page, deep links, every file it loads and its CSP. Without `dist/` these tests are
skipped (so on the Host, which has no Node and no build, they are).

`scripts/node-icu-workaround.mjs` is preloaded by the npm scripts: the VM image's Node
(Fedora `nodejs22` 22.23.1, built for ICU 78 but running against libicu 77) crashes in
`Intl.Segmenter`, which the build tools use only to measure terminal output. On a working
Node it does nothing.

## In CI

The `ui` job of `.github/workflows/ci.yml` runs `npm ci` (which fails when the lockfile and
`package.json` disagree), `npm run prepare:nuxt`, `npm test` and `npm run generate`, then
`tests/test_control_room_ui.py` against that `dist/`; there `AGENTBOX_REQUIRE_UI_BUILD=1`
makes a missing build a failure instead of a skip. The build is not uploaded: an artifact
exists only for a Release, whose workflow builds the UI for its RPM the same way (ADR 0011,
#81, #83). The `python-tests` job has no build, so those tests skip there.

## On the Host

The RPM of a Release brings the UI build with it, in `/usr/share/agentbox/web/ui/` (symbolic
links in the build are dropped). A Git checkout on the Host has no `dist/`.

## Layout

```
app/
  app.vue                  UApp, the layout, the page
  error.vue                the whole window when the shell itself fails (Nuxt's own error page
                           never shows)
  layouts/default.vue      shell: sidebar navigation, top bar (title, and what the page puts
                           there: components/PageBar), reload prompt, connection notice, page
                           area (components/fault/FaultBoundary), host bar at the foot
  layouts/bare.vue         sign-in
  middleware/auth.global   every page but /sign-in needs a session (GET /session)
  pages/                   /sign-in, /vms, /vms/<vm>/{overview,web,access,config,log,pair},
                           /allowlist, /watchlist, /activity, /system, /settings; [...path] for
                           every other address (this page does not exist). /watchlist has the
                           tabs Alerts (with the Harmless marks; counts the open Alerts), Check a
                           domain, Lists (Watchlist entries, then the Legitimate domains) and
                           Feeds (marked while a Feed is missing, out of date or failed), with
                           a Watchlist that cannot be read above the tabs; /system has Host,
                           Images and Builds (marked while an Image's newest Build failed or
                           was rejected), GitHub App and Services (marked while a unit failed),
                           with the Host reboot notice and the Host's warnings above the tabs;
                           a VM's Web tab is marked while Open web is on, its Access tab while
                           a Workflow grant is active. The open tab is `?tab=<key>`
                           (useTabQuery; the first tab stays out of the address), so
                           `/system?tab=images` is a link. The check, Lists and Images tabs
                           stay mounted once opened (a typed domain and its result, an entry
                           not yet added, a running Build's log: useVisited); the others mount
                           while open, the GitHub App's so that it is read again whenever it
                           opens (ADR 0026). Every page follows one pattern: the shell's top bar
                           says where you are and holds the page's facts (the VM list's and the
                           Allowlist's count) and actions (New VM, refresh, Add entry, Settings'
                           Save and Discard) through PageBar; tabs below where a page has several
                           jobs; the host bar is a slim line at the foot. /settings has one tab
                           per group of Settings that has keys (Resets and Builds, New VMs,
                           Allowlist and detection, Control Room, Other for keys this UI does not
                           know), then Notifications (this browser's); the draft lives in
                           useSettings, so it survives switching tabs and one Save sends the
                           changes of all tabs; a tab with an unsaved change or a field with a
                           problem is marked, and the notices stay above the tabs. /activity
                           keeps its filter row sticky at the top of the page area
  components/              PageBar (what a page puts into the top bar: #info, #actions), PageTabs
                           (the tab row: switching in place or links, a count, a mark),
                           IconButton (an icon-only button: its label is tooltip and aria-label),
                           InfoTip (a tooltip for an icon or value that is no control; every
                           icon that stands alone says what it means), ConnectionStatus, ConnectionNotice, HostBar, LanguageSwitch,
                           SignOutButton, VmList, VmStateBadge, PlaceholderView, ReadFailure
                           (where a failed read of a resource shows), ChangeFailure (a failed
                           change at its form), FailureText (a failure's text with Details)
  components/fault/        FaultBoundary (a fault that stops the page shows in the page area,
                           cleared by going elsewhere), FaultView (unknown address, stopped view,
                           failed shell), FaultDetails (the message, folded away, copyable)
  components/activity/     ActivityFilters, ActivityList
  components/host/         HostTiles, Sparkline (the System page's Host tab, where the host bar leads)
  components/system/       SystemHostReboot, SystemWarnings (the Host's warnings), SystemImages, SystemImageCard, SystemImageDefinition
                           (the Containerfile: link, text), SystemBuildLog,
                           GithubAppSection (App, Installations, replace App ID/key), SystemServices
  components/vm/           VM detail: Overview and Configuration (their tabs), Actions (top bar),
                           NotResponding, ConfirmDialog, DeleteDialog,
                           ImageDialog, MemoryDialog, ContainerImageCleanupDialog, CreateDialog (VM list), LogView (Log tab),
                           PairView (Pair tab)
  components/allowlist/    EntryList, AddDialog, Refusal (/allowlist and the Web tab),
                           OpenWeb, BlockedList (Web tab)
  components/watchlist/    AlertsPanel, DomainCheck, HarmlessList, HandList (Watchlist entries),
                           LegitimateList, Feeds, SignalList, SignalBadges
  components/access/       GithubOwners, ClaudeToken, SshAccess, GithubTokens (Access tab), ConfirmDialog
  components/settings/     SettingsForm (tabs, notices, top-bar actions, Notifications tab), SettingsField
  components/notifications/  NotificationsPreferences, NotificationsReloadPrompt
  composables/             useSession (with `default_language` from GET/POST /session), useLive
                           (the one live connection), useVms and useSystem (the pushed VM list
                           and the state of `agentbox watch`, the Host reboot and the services),
                           useLanguage (the switch with Automatic; the sign-in page's order and
                           `default_language`, both applied by the auth middleware), useErrorText
                           (API error code -> translated text), useAlerts (every VM's Alerts: the
                           panel and the Watchlist's tab count read the same copies), useVisited, useTabQuery (the open tab as ?tab=), useNow, useActivity, useHost,
                           useImages (the resource `images`,
                           rebuilds, Update now), useSettings,
                           useNotifications (this browser's preference, the `notification`
                           listener), useReloadPrompt (own version vs. the resource `version`),
                           useWhen (times in the UI language), useChangeToast (a failed change
                           without a form: a toast that stays, with Details), useFaultToast (a fault the UI can
                           go on from: a toast that stays, with Details), useEntryDialog (a list's
                           dialogs for an entry and their changes), useLaterChange (a VM change
                           that applies later: the Restart offered, or a toast that says when)
  plugins/faults.client.ts Vue's error handler (a fault outside the page area: a toast for one in an
                           event handler, else error.vue) and unhandled promise rejections (a toast);
                           nothing about a fault is sent to the Host
  utils/api.ts             fetch for /api/v1: X-Agentbox: 1 on changes, ApiError with the code
  utils/resources.ts       the resources module: every resource declared once, the cache
                           (TanStack Query), the table of what an event does, useResource, change
  utils/live.ts            the connection only: the EventSource, reconnect, dead stream, and
                           `live.on(name, fn)`, which hands every event on
  utils/language.ts        the choice in this browser (localStorage; none: Automatic), else
                           `default_language` of the Settings if en or de (once signed in), else
                           the browser's language, else English; the sign-in page skips the Settings
  utils/signInLink.ts      the token of a sign-in link in the sign-in page's fragment (#link=)
  utils/failures.ts        where a failure of the API appears, by its kind; Details of it
  utils/faults.ts          a fault's message for Details (never its stack), which faults leave the
                           view usable
  utils/activity, clock, host, images, notifications, settings, vmRules, access
                           plain functions for the views above (formatting, filters, merging
                           events, validation); Vitest tests them without a component
public/notification-sw.js  service worker that only shows notifications (Android's Chrome
                           has no `new Notification`); served by the backend as a file
i18n/locales/{en,de}.ts    UI strings of the shell; every API error code has a translation
i18n/locales/{en,de}/<area>.ts   strings per area (access, activity, change, fault, notifications, read,
                           settings, system, vm), spread into en.ts and de.ts (vm.ts sits under `vm`)
test/                      Vitest
test/fixtures/             what the package records and decides, written by tests/test_activity_contract.py
```

### Server data: the resources module

Server data lives in one cache, in `app/utils/resources.ts` ([ADR
0026](../../docs/adr/0026-the-control-room-ui-holds-server-data-in-one-cache.md)). The resources
it holds: `vms` (`GET /vms`: the VMs and the problems of their records) and `system` (`GET
/system`: `agentbox watch`, the Host-reboot notice, the services and their warnings), which the
stream pushes, `images` (`GET /images`), `pairings` (`GET /vms/<vm>/pairings`), `githubApp`
(`GET /github-app`), `githubTokens` (`GET /vms/<vm>/github-tokens?since=`), `sshConfig` (`GET
/vms/<vm>/ssh-config`), `containerfile` (`GET /images/<image>/containerfile`, read only while
its panel is open), `host` (`GET /host`: the Host's current sample and 30 minutes of history),
`buildLog` (`GET /images/<image>/log?build=`: a Build's log), `activity` (`GET /activity`: a
timeline for a filter), `settings` (`GET /settings`: the Settings form holds a draft of them; a
VM's defaults and Open web's longest duration read them too), `allowlist` (`GET
/allowlist?vm=`), `vmAllowlist` (`GET /vms/<vm>/allowlist`), `forbids` (`GET
/vms/<vm>/forbids`), `blocked` (`GET /vms/<vm>/blocked`, at most one read a second: `spacing`),
`watchlist` (`GET /watchlist`, with the Feeds), `legitimate` (`GET /watchlist/legitimate`),
`harmless` (`GET /watchlist/harmless`), `alerts` (`GET /vms/<vm>/alerts`, one copy per VM),
`domainCheck` (`GET /watchlist/check?domain=`), `regexCheck` (`GET /regex/check`, read when
asked), `vmLog` (`GET /vms/<vm>/logs`: a VM's journal for the filters applied) and `version`
(`GET /version`: the UI build installed and the Release; the reload prompt takes the build of
its first answer as the page's own and keeps it through later reads). Every view reads through
it, pushed data included; `utils/live.ts` holds none.

- **Declaring a resource**: one line in `RESOURCES`, its name, its path and the type of its answer
  (`images: declare<ImagesOverview>('/images')`); one with parameters takes its path from them
  (`pairings: declare<Pairings, { vm: string }>(p => `/vms/${p.vm}/pairings`)`). The key in the
  cache is `[name]`, or `[name, params]`: one copy per set of parameters. A resource whose changes
  the Host sends no event about is declared `fresh` (`githubApp`: an App installed on GitHub;
  `blocked`: most refusals send no event; `allowlist`, `vmAllowlist` and `forbids`: their counts
  of the last 24 hours): it is read again whenever a view of it opens (the owner on #216). A VM's
  Paired devices are not: `agentbox watch` records a device that paired inside Orca or is gone in
  Activity, and that entry marks them stale like any other. A device's `last_seen_at` in the Pair
  view is as of the last read: a device entry or Refresh reads it again. A code the Host answers for a state, not a failure, is
  declared in `states` and read as data (`github_app_missing`: no App set up, `{ apps: [],
  missing: [], none: true }`; `readings_unavailable`: a Host without a sampler), so a later failed
  read keeps that state, not an older overview. A resource read on from where its copy is takes
  the held copy in its path and declares `merge`, which joins the answer to it (`buildLog`: after
  the held cursor, the lines joined with `appendLines`). Such a resource also declares `missed`,
  what its copy becomes when a reconnect could not resume (`buildLog`: a gap, so that later events
  are not kept past what was missed until it is read), and `readOn`, whether a copy read still has
  a gap (an answer cut short): it is read on right after. One that each opening of its view reads
  anew is declared `forget`: not kept once no view shows it (`vmLog`: each opening of the Log tab
  and each "Show" is a new copy, the newest entries; while following, what one answer could not
  hold comes with the next poll). One the API asks to read at most so often declares `spacing`
  (`blocked`: 1000 ms): a stale mark comes no sooner than that after the last read of the copy
  ended, and after a read on the way ends. One the stream pushes whole, on connect and whenever it
  changes, is declared `pushed` (`vms`, `system`): an event writes its copy also when there is
  none yet, the copy stays while no view shows it, and neither a view that opens nor a reconnect
  that could not resume reads it; its GET is the fallback, for a row that marks it stale
  (`agentbox watch` running again: the VM list) and for Retry. One whose first copy an event may
  bring is declared `seeds` (`host`: a sample before GET /host answers, which then brings the
  history).
- **Asking for one**: `const images = useResource('images')` gives `data` (undefined until an
  answer came), `loading` (nothing yet and a read on the way), `fetching` (a read on the way, the
  first or a read again), `error` (why the last read failed) and `retry()`. Every view that asks
  shares one copy and one read. `{ params: () => ({ vm }) }` names the parameters of a resource
  that has them; when they change, the view reads the new ones. `{ enabled: open }` reads only
  while a dialog is open; `{ extra: true }` declares a read whose failure the view does not show;
  `{ keepPrevious: true }` shows the copy of the parameters before while the new one is read
  (another period; a view of another VM is another component), and `previous` says so. `{ every:
  ms }` reads it again by the clock: never the module's choice, only a view's own (the Log tab
  while it follows). A view does not know the path, when to read, or how to drop a late answer. A
  view that shows several copies together asks with `useResourceEach(name, { params: () => [...]
  })` (the Alerts of every VM): one resource object per set of parameters, each with its data,
  failure and Retry. A failure names the copy's parameters (`read.resources.alerts`: "the Alerts
  of {vm}").
- **Showing a failed read**: `<ReadFailure :resource="images" />`, in place of the section.
  When nothing was read yet, it says what could not be read and why (`useErrorText`), with Retry.
  When data is shown, the data stays and a small notice says it could not be refreshed, with
  Retry. While the live connection is down it shows nothing: the connection notice says that.
  It also shows nothing for a read that could not reach the Control Room (`ApiError` code
  `network`) before the stream is live, which the next `hello` reads again. Once the stream is
  live, such a read shows like any other. For an extra it shows nothing. It offers no "Details"
  yet: the Host's text is shown only once #215 has checked that it cannot carry a secret.
- **What an event does** (`ON_EVENT`): an event that carries the whole object is
  written into the cache (`state` as the VM list, sorted, and `vm` into it, replacing that VM;
  `watch`, `host-reboot` and `services` into `system`; `version` into `version` once it was read;
  `build`, through `applyBuild`; each `host` sample as the current one of `host`, appended to its
  history through `appendSample`; the lines of a `build-log` event to that Build's `buildLog`, a
  row with `writeParams`, until one says lines were skipped: then later lines are not kept and the
  gap is read after the held cursor; each `activity` entry into every `activity` timeline whose
  filter it passes, by agentbox's text or the words the UI shows for it in its language, through
  `addEntry`: a row with `writeEach`, which reaches every copy with its parameters). An event that
  only says something changed marks the resource stale: `vms` after a `watch` event that says
  `agentbox watch` runs again (VM state may have changed unseen while it did not); `images` after
  a `build` event whose status is not `running` (and that Build's `buildLog`, for the end of it)
  or that `applyBuild` cannot place, after `updating` of the `services` event goes from true to
  false, when the version check (`agentbox-versions.service` in the `services` event) stops
  running (started by hand, it records no Activity entry); `blocked` of the VM after its `alert`
  and `held` events, and its `alerts` after its `alert` events; `githubTokens` of the event's VM after a `github-token`
  event, `sshConfig` of a VM when its `vm` event turns SSH access on or off or brings a new host
  key (a row with `key` compares each VM with its own event before, `known` from each `state`
  event). A write keeps a stale mark and a failed read's error. A stale resource
  that a view shows is read again; one that nothing shows is read when a view next asks for it. A
  new event that changes a resource needs a row here; without one, the view shows old data until
  the next reconnect or reload.
- **What an Activity entry makes stale** (#219): each entry names the resources it makes stale
  (`stale`), from the Host's table `agentbox/stale.py`; the module marks those, of the entry's VM
  or Image where the resource's declaration says how (`ofEntry`: `pairings`, `alerts`,
  `githubTokens`, `blocked`, `sshConfig` of the entry's VM, `containerfile` of the Image its `name`
  parameter names; every copy when the entry gives none). `vmAllowlist` and `forbids` have no
  `ofEntry`: a VM's entries list those for all VMs, with the Forbids of every VM they meet. A new
  Activity code is a row in `agentbox/stale.py`, not here; `tests/test_activity_contract.py` fails
  for one without a row, and `test/package-rules.test.ts` for a name this module does not have.
  The test fakes (`test/fakes.ts` `asTheHostSends`) add the names to an entry a test sends without
  them, from the same table (`test/fixtures/package-rules.json`).
- **An event during a read**: an event written while a read of its resource is on the way is
  applied to that read's answer as well, and a copy that turns stale during its read is read once
  more right after it (a spacing after it, for one declared with `spacing`) (once for a whole
  burst; other copies of the resource are not). The older answer never undoes an event.
- **When data is read again**: only for a reason the stream or the owner gives: a row of the
  table, a change made in this browser, a `hello` with `resumed: false` that is not the first
  (everything is stale), any `hello` for the reads that could not reach the Control Room, or
  Retry. Never by the module's clock (a view may choose its own, `every`), never on window focus,
  never as an automatic retry.
- **A change made in this browser**: every change is declared once in `CHANGES`, its request
  from the view's arguments and what it makes stale (`rebuild: declareChange((image: string) =>
  ({ method: 'POST', path: '/builds', body: { image } }))`). A view asks for it by name:
  `const start = useChange('rebuild', { form, own, failed })` gives `run(args)` (an `{ ok, data }`
  or `{ ok: false, error }`; nothing while one runs), `busy`, `error`, `shown`, `text` (`shown`
  in the UI's words, for a view that puts it at one field) and `reset()`; it is a TanStack Query
  mutation. After it, the resources it changes are read again once: through the change's own
  Activity entry and what it names (`stale`), or, for a change that records no entry, through
  the `stale` of its declaration (none so far). Every change of the UI is declared there; only
  signing in and out (`composables/useSession.ts`) are not. A view does not read again itself,
  with one exception the owner settled on #215: the Settings form holds a draft, so it reads the
  Settings right after its own save (and after one that failed with a 5xx, as agentbox may have
  stored it, keeping what is typed); its Activity entry, coming after that, reads them once more. The
  request (a secret's value, a key) is not kept once the change is done: the mutation is reset
  and dropped from the cache at once.
- **Where a failed change appears** (`utils/failures.ts`, decided once by its kind, when the
  change fails): one sent from a form or a dialog (`form: true`), a refusal included, at that
  form, with `<ChangeFailure :error="start.shown.value" />`; one without a form, a refusal
  included, as a toast that stays until dismissed (title from `failed`); an ended session on the
  sign-in page; a Control Room out of reach while the connection notice says the live connection
  dropped in that notice alone (otherwise nothing else would say it, so the change's own place
  does). A view names in `own` only the codes it words itself: `build_running` and
  `update_running` beside the Images' buttons, `domain_suspicious` of an Allowlist entry for a
  domain (`AllowlistRefusal`, with its Signals and how to lift them), `force_required` of the
  Watchlist and the Legitimate domains and `watchlist_recreate_force_required` of the Watchlist
  (with the command for the Host), and SSH access's `ssh_missing`, `ssh_pending` and
  `ssh_not_applied` (saved, only not yet in the VM: a warning in the section, whichever change it
  was). The module presents none of them, and the view reads them from `error`.
- **Details** of a failure: its code and the Host's `message`, which the backend always words
  itself; never its `detail`, which may pass on another program's output, from inside a VM too
  (docs/control-room-api.md, "Errors").
- **Timing**: `notifyManager.setScheduler(queueMicrotask)` at the top of the module. Answers
  reach the views in a microtask, not in the `setTimeout(0)` of query-core's default. The app
  and the tests take the same path, and a test waits with `flushPromises()`.
- **Tests**: `resetLiveForTests()` also clears the cache. Signing out clears it as well
  (`clearResources`).

### Subscribing to the live stream

`useLive()` owns the one `EventSource` and only the connection: its state (`connection`,
`stream`, `retryAt`, `attempts`), the reconnect and the dead stream. Every event goes to its
subscribers, `const off = live.on('activity', (data) => ...)` (names in `PUSHED_EVENTS` and
`STREAM_EVENTS` in `utils/live.ts`; `hello` works too). The resources module subscribes to them
all and writes what they carry into its cache, so a view never knows whether its data was read
or pushed. Events are whole objects, so a repeat does no harm. Subscribe in a composable and
call `off()` in `onScopeDispose`. A throwing listener does not stop the others. No view reads
on an event itself: its data comes from the resources module, whose table `ON_EVENT` and the
names an Activity entry gives (`stale`, from `agentbox/stale.py`) are the one way data is kept
current; a new event that changes a resource is a row in `ON_EVENT`, a new Activity code one in
`agentbox/stale.py`.

### Activity entries and the package's rules

`test/fixtures/activity-entries.json` holds Activity entries the package really records, one per
form (action, outcome, error code, the parameters with the values words choose from and the kind of
any other value, what it makes stale), as `agentbox activity --json`
hands them over. `tests/test_activity_contract.py` writes it from the real CLI, the tests that
record events and the services' log lines, and fails when the package records other forms; it
says how to write the file again (`AGENTBOX_WRITE_FIXTURES=1 python3 -m unittest
tests.test_activity_contract`). `test/activity-contract.test.ts` words every entry in both
languages: it fails for an entry whose sentence falls back to its stored English text, for a
failure whose error code it cannot translate, for a placeholder of a message it uses that gets no
value (an error's parameters too: vue-i18n shows it blank), and for a parameter its words do not
read, unless `STORED` or `NOT_WORDED` there say why; an exception no entry needs any more fails it
too. So a parameter renamed on
either side fails a test instead of showing the English text.

`test/fixtures/package-rules.json` holds the package's verdicts on sample values for the rules
`utils/vmRules.ts` and `utils/access.ts` copy (VM names, reserved names, GitHub owners, which of
an Allowlist entry and a Forbid wins) and the table of `agentbox/stale.py` (#219);
`test/package-rules.test.ts` checks the copies against them, and that every name the table may
give is a resource of `utils/resources.ts`. The same Python test writes it.

### Adding an i18n area

Create `i18n/locales/en/<area>.ts` and `i18n/locales/de/<area>.ts`, each
`export default { <area>: { ... } }` with the same keys, import both in `en.ts` and `de.ts`
and spread them into the exported object (as `activity` is). `test/i18n.test.ts` fails when
the two languages differ. Keep a new area's strings out of the shared files otherwise, so
parallel work on different views does not conflict.

## Keeping the Content-Security-Policy at 'self'

The backend allows only files from the same origin plus the inline `<script>`/`<style>` of
`index.html` by hash. Anything added at runtime as a `<style>` or `<script>` element, or a
`style="..."` attribute in HTML, is blocked (Vue's `:style` is fine). Hence, in `nuxt.config.ts`:

- Nuxt UI's colors plugin is removed; its CSS variables are in `app/assets/css/colors.css`
  (`node scripts/colors-css.mjs` after changing the colors in `app/app.config.ts`).
- Icons render as SVG elements from the bundled `@iconify-json/lucide`, never the Iconify API.
- Fonts come from `@fontsource-variable/*` files via `main.css` (`@nuxt/fonts` is off: it
  would fetch from Google Fonts).
- color-mode does not add a transition-blocking `<style>`; no loading template.

Avoid components that inject styles: `UDrawer` (vaul) and the sidebar's `mode="drawer"`,
and `UBanner` with an `id` (persistence script).
