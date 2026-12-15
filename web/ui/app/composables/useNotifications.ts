// Browser notifications: the per-browser preferences, the permission, and the listener
// that turns `notification` events into browser notifications.
import { onScopeDispose, ref } from 'vue'

const prefs = ref<Prefs>(defaultPrefs())
const support = ref<Support>('unsupported')
let loaded = false
const shown: string[] = []

function ensureLoaded() {
  if (loaded) return
  loaded = true
  prefs.value = loadPrefs()
  support.value = notificationPermission()
}

function forget(key: string) {
  const i = shown.indexOf(key)
  if (i >= 0) shown.splice(i, 1)
}

/** Preferences and permission, for the Settings page. */
export function useNotificationPrefs() {
  ensureLoaded()
  return {
    prefs,
    support,
    setKind(kind: NotificationKind, on: boolean) {
      prefs.value = { ...prefs.value, [kind]: on }
      savePrefs(prefs.value)
    },
    async enable() {
      support.value = await requestNotificationPermission()
      return support.value
    },
    refresh() {
      support.value = notificationPermission()
    },
  }
}

/** The words of a notification in the UI language. */
export function useNotificationText() {
  const { t, te } = useI18n()
  return (n: NotificationEvent): { title: string, body: string } => {
    // an Alert whose VM was paused for it (agentbox alert-watch, #11) has words of its own
    const kind = n.kind === 'alert' && n.paused === true ? 'alert-paused' : n.kind
    const key = `notifications.text.${kind}`
    const params = {
      vm: n.vm ?? '',
      domain: String(n.domain ?? ''),
      signals: Array.isArray(n.signals) ? n.signals.join(', ') : '',
      request: String(n.request ?? ''),
      image: String(n.image ?? ''),
      build: String(n.build ?? ''),
      value: String(n.value ?? ''),
      threshold: String(n.threshold ?? ''),
      sensor: String(n.device ?? n.reading ?? ''),
      seconds: String(n.seconds ?? ''),
    }
    return {
      title: te(`notifications.title.${kind}`) ? t(`notifications.title.${kind}`, params) : t('notifications.title.other'),
      body: te(key) ? t(key, params) : n.text,
    }
  }
}

/** Where the service worker says a clicked notification leads, when it focuses this window for
 * it (OPEN_MESSAGE): go() gets the path, only one inside the app (openedPath). While the view
 * that calls it is shown: the app shell, and the sign-in page, which has no shell. */
export function useOpenMessage(go: (path: string) => void) {
  const fromWorker = (event: MessageEvent) => {
    const path = openedPath(event.data)
    if (path) go(path)
  }
  const workers = typeof navigator !== 'undefined' && typeof navigator.serviceWorker?.addEventListener === 'function'
    ? navigator.serviceWorker
    : null
  workers?.addEventListener('message', fromWorker)
  onScopeDispose(() => workers?.removeEventListener('message', fromWorker))
}

/** Shows the browser notification for each `notification` event (once per event, whatever
 * the preferences say about its kind), and goes where one leads when it is clicked, also when the
 * service worker focuses this window for it. Call once, from the app shell. */
export function useNotificationListener() {
  ensureLoaded()
  const live = useLive()
  const router = useRouter()
  const words = useNotificationText()
  const go = (url: string) => { void router.push(url) }
  useOpenMessage(go)
  const off = live.on('notification', (data: unknown) => {
    if (!isNotificationEvent(data) || !isKnownKind(data.kind) || !prefs.value[data.kind]) return
    if (notificationPermission() !== 'granted') return      // not remembered: allowing it later shows the next one
    const key = notificationKey(data)
    if (shown.includes(key)) return
    shown.push(key)
    if (shown.length > 200) shown.shift()
    const { title, body } = words(data)
    void showBrowserNotification({ title, body, tag: key, url: notificationUrl(data) }, go)
      .then((done) => {
        if (!done) forget(key)
      })
  })
  onScopeDispose(off)
}

/** Tests only. */
export function resetNotificationsForTests() {
  loaded = false
  shown.length = 0
}
