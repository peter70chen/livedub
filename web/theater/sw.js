// Shows that a shared video is being prepared, and brings the page to it.
const TEXT = "LiveDub 已開始準備，點此前往";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("push", e => {
  let url = "/theater";
  try { url = e.data.json().url || url; } catch { /* the notification is shown in any case: iOS insists */ }
  e.waitUntil(self.registration.showNotification("LiveDub", { body: TEXT, icon: "/theater/icon-192.png?v=20261227c", data: { url } }));
});

self.addEventListener("notificationclick", e => {
  e.preventDefault();
  e.notification.close();
  let url = new URL(e.notification.data?.url || "/theater", self.location.origin);
  if (url.origin !== self.location.origin) url = new URL("/theater", self.location.origin);
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(windows => {
    const page = windows.find(w => new URL(w.url).pathname === "/theater");
    if (!page) return self.clients.openWindow(url.href);
    page.postMessage({ type: "open", url: url.href });
    return page.focus().catch(() => self.clients.openWindow(url.href));
  }));
});
