// Only shows notifications and, when one is clicked, takes the Control Room where it leads
// (Android's Chrome allows notifications through a service worker only): a Control Room window
// that is open is focused and asked to go there (the message agentbox-open, which the page
// checks again, utils/notifications.ts openedPath; the sign-in page keeps it as where to go after
// signing in), else a new window opens there. Only paths inside the app. No caching, no fetch
// handler.
self.addEventListener('install', () => self.skipWaiting())
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()))
self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  const asked = event.notification.data && event.notification.data.url
  const inside = typeof asked === 'string' && asked.startsWith('/') && !asked.startsWith('//') && !asked.includes('\\')
  const url = inside ? asked : '/activity'
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windows) => {
    for (const client of windows) {
      if ('focus' in client) {
        client.postMessage({ type: 'agentbox-open', url })
        return client.focus()
      }
    }
    return self.clients.openWindow(url)
  }))
})
