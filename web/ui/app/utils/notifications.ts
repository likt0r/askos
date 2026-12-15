import { looksLikeDomain } from './access'
import { safeRedirect } from './redirect'
import { VM_NAME } from './vmRules'

// Browser notifications (#21): which event kinds a browser shows is a per-browser
// preference (localStorage); the browser's permission is asked once, by a click.

/** `kind` of the `notification` event (docs/control-room-api.md "Notifications"). */
export const NOTIFICATION_KINDS = [
  'alert', 'held', 'github-refused', 'build-failed', 'build-rejected', 'host-reboot', 'temperature',
] as const
export type NotificationKind = (typeof NOTIFICATION_KINDS)[number]

export interface NotificationEvent {
  time: string
  kind: string
  severity: 'warning' | 'critical' | string
  vm: string | null
  text: string
  [key: string]: unknown
}

export type Prefs = Record<NotificationKind, boolean>

export const PREFS_KEY = 'agentbox-notifications'

export function defaultPrefs(): Prefs {
  return Object.fromEntries(NOTIFICATION_KINDS.map(k => [k, true])) as Prefs
}

export function loadPrefs(storage: Pick<Storage, 'getItem'> | null = safeStorage()): Prefs {
  const prefs = defaultPrefs()
  try {
    const raw = storage?.getItem(PREFS_KEY)
    const stored = raw ? JSON.parse(raw) as Record<string, unknown> : {}
    for (const kind of NOTIFICATION_KINDS) {
      if (typeof stored[kind] === 'boolean') prefs[kind] = stored[kind] as boolean
    }
  }
  catch {
    // unreadable: the defaults
  }
  return prefs
}

export function savePrefs(prefs: Prefs, storage: Pick<Storage, 'setItem'> | null = safeStorage()) {
  try {
    storage?.setItem(PREFS_KEY, JSON.stringify(prefs))
  }
  catch {
    // private mode: the preference lasts until the page closes
  }
}

function safeStorage(): Storage | null {
  try {
    return localStorage
  }
  catch {
    return null
  }
}

export function isKnownKind(kind: unknown): kind is NotificationKind {
  return typeof kind === 'string' && (NOTIFICATION_KINDS as readonly string[]).includes(kind)
}

export function isNotificationEvent(data: unknown): data is NotificationEvent {
  const n = data as NotificationEvent | null
  return !!n && typeof n.kind === 'string' && typeof n.text === 'string'
}

/** The same notification twice (a resumed stream replays, two tabs) is shown once. The key is
 * the whole event, so two that differ only in an extra field (two sensors, two Builds) are
 * two notifications; it also serves as the notification's `tag`. */
export function notificationKey(n: NotificationEvent): string {
  return JSON.stringify(Object.keys(n).sort().map(k => [k, n[k]]))
}

/** The query of a VM's Web tab that names a destination of its blocked list whose Allow dialog
 * opens (#39): only a row of that list opens it, and nothing is allowed without its confirmation. */
export const ALLOW_QUERY = 'allow'

/** A destination as the `allow` query or a `held` notification may name it: a domain in the form
 * the proxy logs one (lowercase labels, at most 253 characters), else null. The notification's
 * fields come from the VM's proxy line and the query from any link, so neither is trusted. */
export function allowTarget(value: unknown): string | null {
  return typeof value === 'string' && value.length <= 253 && looksLikeDomain(value) ? value : null
}

/** Where a click on the notification leads: a held destination to its VM's blocked list, with
 * the Allow dialog of the destination open there (ALLOW_QUERY). */
export function notificationUrl(n: NotificationEvent): string {
  if (n.kind === 'host-reboot' || n.kind === 'temperature') return '/system'
  if (n.kind === 'held' && typeof n.vm === 'string' && VM_NAME.test(n.vm)) {
    const domain = allowTarget(n.domain)
    return `/vms/${n.vm}/web` + (domain ? `?${ALLOW_QUERY}=${encodeURIComponent(domain)}` : '')
  }
  return '/activity'
}

/** The message the service worker sends a Control Room window it focuses on a click, so that
 * window goes where the notification leads (public/notification-sw.js). */
export const OPEN_MESSAGE = 'agentbox-open'

/** The path inside the app a message of the service worker names, else null. */
export function openedPath(data: unknown): string | null {
  const m = data as { type?: unknown, url?: unknown } | null
  if (!m || m.type !== OPEN_MESSAGE || typeof m.url !== 'string') return null
  return safeRedirect(m.url) === m.url ? m.url : null
}

export type Support = 'unsupported' | NotificationPermission

export function notificationPermission(): Support {
  return typeof Notification === 'undefined' ? 'unsupported' : Notification.permission
}

/** Asks the browser for permission; call it from a click. */
export async function requestNotificationPermission(): Promise<Support> {
  if (typeof Notification === 'undefined') return 'unsupported'
  try {
    return await Notification.requestPermission()
  }
  catch {
    return Notification.permission
  }
}

export interface Shown { title: string, body: string, tag: string, url?: string }

/** Shows a notification. Desktop browsers take `new Notification`, which works with the tab
 * in the background; a click focuses the window and go() takes it to the notification's url.
 * Android's Chrome refuses it and needs a service worker for it, which focuses a Control Room
 * window and sends it OPEN_MESSAGE, or opens one at the url. */
export async function showBrowserNotification(n: Shown, go: (url: string) => void = () => {}): Promise<boolean> {
  if (notificationPermission() !== 'granted') return false
  const url = n.url ?? '/activity'
  const options = { body: n.body, tag: n.tag, data: { url } }
  try {
    const notification = new Notification(n.title, options)
    notification.onclick = () => {
      try {
        window.focus()
      }
      catch {
        // not allowed
      }
      notification.close()
      go(url)
    }
    return true
  }
  catch {
    // fall through to the service worker
  }
  try {
    if (!('serviceWorker' in navigator)) return false
    const registration = await navigator.serviceWorker.register('/notification-sw.js')
    let timer: ReturnType<typeof setTimeout> | undefined
    const ready = await Promise.race([
      navigator.serviceWorker.ready,
      new Promise<null>((resolve) => { timer = setTimeout(() => resolve(null), 5000) }),
    ]).finally(() => clearTimeout(timer))
    await (ready ?? registration).showNotification(n.title, options)
    return true
  }
  catch {
    return false
  }
}
