self.addEventListener("push", event => {
  const id = event.data?.json()?.call_id;
  if (!/^[a-f0-9]{12}$/.test(id)) return;
  event.waitUntil(self.registration.showNotification("CRUCI is calling", {
    body: "Tap to answer a two-way voice call.",
    icon: "/static/icon-192.png", tag: "cruci-call", data: {id}
  }));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const id = event.notification.data.id;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({type:"window", includeUncontrolled:true});
    const tab = windows.find(w => new URL(w.url).origin === self.location.origin);
    if (tab) {
      await tab.focus();
      tab.postMessage({type:"answer-alert", id});
    } else {
      await self.clients.openWindow("/?answer_call=" + encodeURIComponent(id));
    }
  })());
});
