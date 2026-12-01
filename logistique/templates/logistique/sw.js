{% load static %}// Relota Logistique — service worker
// Reçoit les notifications même quand l'application est fermée.

const ICONE = "{% static 'logistique/icones/icone-192.png' %}";
const BADGE = "{% static 'logistique/icones/badge-96.png' %}";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let d = {};
  try { d = event.data ? event.data.json() : {}; } catch (e) { d = { body: event.data && event.data.text() }; }
  const titre = d.title || "Relota Logistique";
  event.waitUntil(self.registration.showNotification(titre, {
    body: d.body || "",
    icon: ICONE,
    badge: BADGE,
    tag: d.tag || undefined,
    renotify: !!d.tag,
    data: { url: d.url || "/" },
    vibrate: [120, 60, 120],
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL((event.notification.data && event.notification.data.url) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const fenetres = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const f of fenetres) {
      if (f.url.startsWith(self.location.origin) && "focus" in f) {
        await f.focus();
        if ("navigate" in f) return f.navigate(url);
        return;
      }
    }
    return self.clients.openWindow(url);
  })());
});

// Si le navigateur renouvelle l'abonnement, on le renvoie au serveur
self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil((async () => {
    const ancien = event.oldSubscription;
    const nouveau = event.newSubscription || await self.registration.pushManager.subscribe(ancien.options);
    await fetch("{% url 'push_abonner' %}", {
      method: "POST", credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(nouveau),
    });
  })());
});
